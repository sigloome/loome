"""Scheduling config and quota-pool selector (IN-3fbe9580, subtask S5).

Standard library only. `select_pool` is pure: buckets and clock are inputs.
Config layers: loome default < person (user/environments/<env>.json) <
environment profile (<state-root>/environment.json), key `delivery.scheduling`.
Dicts deep-merge; lists and scalars replace.
"""

from __future__ import annotations

import copy
import datetime
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from core.runner.quota import discover_default_pools_with_errors  # noqa: E402
from core.runner import model_tiers as _model_tiers  # noqa: E402

LOOME_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PATH = Path(__file__).resolve().parent / "config" / "scheduling.default.json"
KNOWN_KEYS = {"balancing", "pools", "task_types", "kind_task_type", "cross_host_review",
              "auto_continue", "stale_after_min", "preflight"}
POOL_KEYS = {"host", "primary", "reserve_weekly", "group", "enabled", "model", "task_models", "task_tiers", "probe", "probe_model"}
BALANCING_KEYS = {"enabled"}
AUTO_CONTINUE_KEYS = {"enabled", "jitter_min", "max_attempts"}
PREFLIGHT_KEYS = {"enabled", "backoff_min", "owner_after_min"}
WEEK_S = 7 * 24 * 3600.0
EPSILON = 1e-6


def _deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _read_scheduling(path: Path, errors: list[str]) -> tuple[dict | None, str | None]:
    """Return (delivery.scheduling or None, env name from the file)."""
    if not path.is_file():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        errors.append(f"{path}: invalid JSON ({exc})")
        return None, None
    if not isinstance(data, dict):
        errors.append(f"{path}: must be an object")
        return None, None
    env = data.get("env") if isinstance(data.get("env"), str) else None
    delivery = data.get("delivery")
    if delivery is None:
        return None, env
    if not isinstance(delivery, dict):
        errors.append(f"{path}: delivery must be an object")
        return None, env
    sched = delivery.get("scheduling")
    if sched is None:
        return None, env
    if not isinstance(sched, dict):
        errors.append(f"{path}: delivery.scheduling must be an object")
        return None, env
    return sched, env


def adapters_root() -> Path:
    return Path(os.environ.get("LOOME_ADAPTERS_ROOT") or LOOME_ROOT / "adapters")


def adapter_defaults(root: Path | None = None, errors: list[str] | None = None) -> dict:
    """Tool-specific defaults supplied by the adapters: their pools and the `task_types` order.

    Each adapter's quota package exposes `DEFAULT_POOLS`; a pool's `task_rank` (task type ->
    position, lower first) orders the pools of each task type. Core names no tool.
    """
    pools, failed = discover_default_pools_with_errors(root or adapters_root())
    if errors is not None:
        errors.extend(f"adapter {a!r} quota package failed to import: {e}" for a, e in sorted(failed.items()))
    ranked: dict[str, list[tuple[float, str]]] = {}
    for name, entry in pools.items():
        for tt, rank in (entry.pop("task_rank", None) or {}).items():
            ranked.setdefault(tt, []).append((rank, name))
    return {"pools": pools, "task_types": {tt: [n for _, n in sorted(v)] for tt, v in ranked.items()}}


def load_config(user_root: Path | None = None, default_path: Path | None = None,
                adapters: Path | None = None) -> dict:
    """Merge core default < adapter defaults < person < environment profile.

    Load problems land in `_load_errors`.
    """
    errors: list[str] = []
    cfg = json.loads((default_path or DEFAULT_PATH).read_text(encoding="utf-8"))
    cfg = _deep_merge(cfg, adapter_defaults(adapters))
    root = user_root if user_root is not None else (Path.home() / ".loome")
    env_sched, env_name = _read_scheduling(root / "local" / "environment.json", errors)
    person_sched, _ = _read_scheduling(
        root / "user" / "environments" / f"{env_name or 'local'}.json", errors)
    for layer in (person_sched, env_sched):
        if layer:
            cfg = _deep_merge(cfg, layer)
    if errors:
        cfg["_load_errors"] = errors
    return cfg


def validate_config(cfg: dict, *, adapters: Path | None = None) -> list[str]:
    """Structural validation; returns a list of error strings."""
    errors: list[str] = list(cfg.get("_load_errors") or [])
    if not isinstance(cfg, dict):
        return ["scheduling config must be an object"]
    for k in sorted(set(cfg) - KNOWN_KEYS - {"_load_errors"}):
        errors.append(f"unknown key {k!r}")
    pools = cfg.get("pools")
    if not isinstance(pools, dict) or not pools:
        errors.append("pools must be a non-empty object")
        pools = {}
    for name, p in pools.items():
        if not isinstance(p, dict):
            errors.append(f"pool {name!r} must be an object")
            continue
        if not isinstance(p.get("host"), str) or not p.get("host"):
            errors.append(f"pool {name!r} must have a host")
        for k in sorted(set(p) - POOL_KEYS):
            errors.append(f"pool {name!r}: unknown key {k!r}")
        r = p.get("reserve_weekly", 0)
        if isinstance(r, bool) or not isinstance(r, (int, float)) or not 0 <= r < 1:
            errors.append(f"pool {name!r}: reserve_weekly must be in [0, 1)")
        if not isinstance(p.get("enabled", True), bool):
            errors.append(f"pool {name!r}: enabled must be true or false")
        if not isinstance(p.get("model", ""), str):
            errors.append(f"pool {name!r}: model must be a string")
        tm = p.get("task_models")
        if tm is not None:
            if not isinstance(tm, dict):
                errors.append(f"pool {name!r}: task_models must be an object")
            else:
                tts_raw = cfg.get("task_types")
                for tk, mv in tm.items():
                    if not isinstance(tk, str) or not tk:
                        errors.append(f"pool {name!r}: task_models keys must be non-empty strings")
                    elif isinstance(tts_raw, dict) and tts_raw and tk not in tts_raw:
                        errors.append(f"pool {name!r}: task_models.{tk} references unknown task type {tk!r}")
                    if not isinstance(mv, str):
                        errors.append(f"pool {name!r}: task_models.{tk} must be a string")
        ttm = p.get("task_tiers")
        if ttm is not None:
            if not isinstance(ttm, dict):
                errors.append(f"pool {name!r}: task_tiers must be an object")
            else:
                tts_raw = cfg.get("task_types")
                for tk, spec in ttm.items():
                    if not isinstance(tk, str) or not tk:
                        errors.append(f"pool {name!r}: task_tiers keys must be non-empty strings")
                    elif isinstance(tts_raw, dict) and tts_raw and tk not in tts_raw:
                        errors.append(f"pool {name!r}: task_tiers.{tk} references unknown task type {tk!r}")
                    if not isinstance(spec, str):
                        errors.append(f"pool {name!r}: task_tiers.{tk} must be a string")
                    elif spec.strip():
                        try:
                            tier_name, _ = _model_tiers.parse_tier_spec(spec)
                        except _model_tiers.ModelTierError as exc:
                            errors.append(f"pool {name!r}: task_tiers.{tk} invalid ({exc})")
                        else:
                            host_name = p.get("host")
                            if isinstance(host_name, str) and host_name:
                                manifest = _model_tiers.load_adapter_manifest(
                                    host_name,
                                    adapters_root=adapters if adapters is not None else _model_tiers._default_adapters_root(),
                                )
                                tiers_map = manifest.get("tiers") if isinstance(manifest, dict) else None
                                if not isinstance(tiers_map, dict):
                                    errors.append(
                                        f"pool {name!r}: task_tiers.{tk} cannot resolve host {host_name!r} (missing adapters/{host_name}/model-tiers.json)"
                                    )
                                elif tier_name not in tiers_map:
                                    errors.append(
                                        f"pool {name!r}: task_tiers.{tk} tier {tier_name!r} is not mapped for host {host_name!r}"
                                    )
        if not isinstance(p.get("probe", True), bool):
            errors.append(f"pool {name!r}: probe must be true or false")
        if not isinstance(p.get("probe_model", ""), str):
            errors.append(f"pool {name!r}: probe_model must be a string")
    tts = cfg.get("task_types")
    if not isinstance(tts, dict):
        errors.append("task_types must be an object")
        tts = {}
    for tt, names in tts.items():
        if not isinstance(names, list) or not names:
            errors.append(f"task_types.{tt} must be a non-empty list")
            continue
        for n in names:
            if n not in pools:
                errors.append(f"task_types.{tt} references unknown pool {n!r}")
    ktt = cfg.get("kind_task_type", {})
    if not isinstance(ktt, dict):
        errors.append("kind_task_type must be an object")
    else:
        for kind, tt in ktt.items():
            if tt not in tts:
                errors.append(f"kind_task_type.{kind} references unknown task type {tt!r}")
    bal = cfg.get("balancing", {})
    if not isinstance(bal, dict):
        errors.append("balancing must be an object")
    else:
        for k in sorted(set(bal) - BALANCING_KEYS):
            errors.append(f"balancing: unknown key {k!r}")
        if not isinstance(bal.get("enabled", False), bool):
            errors.append("balancing.enabled must be true or false")
    if not isinstance(cfg.get("cross_host_review", False), bool):
        errors.append("cross_host_review must be true or false")
    ac = cfg.get("auto_continue", {})
    if not isinstance(ac, dict):
        errors.append("auto_continue must be an object")
    else:
        for k in sorted(set(ac) - AUTO_CONTINUE_KEYS):
            errors.append(f"auto_continue: unknown key {k!r}")
        if not isinstance(ac.get("enabled", True), bool):
            errors.append("auto_continue.enabled must be true or false")
        n = ac.get("max_attempts", 3)
        if isinstance(n, bool) or not isinstance(n, int) or n < 1:
            errors.append("auto_continue.max_attempts must be an integer >= 1")
        j = ac.get("jitter_min", [1, 5])
        if (not isinstance(j, list) or len(j) != 2
                or any(isinstance(x, bool) or not isinstance(x, (int, float)) for x in j)
                or not 0 <= j[0] <= j[1]):
            errors.append("auto_continue.jitter_min must be [low, high] minutes with 0 <= low <= high")
    pf = cfg.get("preflight", {})
    if not isinstance(pf, dict):
        errors.append("preflight must be an object")
    else:
        for k in sorted(set(pf) - PREFLIGHT_KEYS):
            errors.append(f"preflight: unknown key {k!r}")
        if not isinstance(pf.get("enabled", True), bool):
            errors.append("preflight.enabled must be true or false")
        b = pf.get("backoff_min", [5, 60])
        if (not isinstance(b, list) or len(b) != 2 or any(isinstance(x, bool) or not isinstance(x, (int, float)) for x in b)
                or not 0 < b[0] <= b[1]):
            errors.append("preflight.backoff_min must be [first, longest] minutes with 0 < first <= longest")
        o = pf.get("owner_after_min", 60)
        if isinstance(o, bool) or not isinstance(o, (int, float)) or o < 0:
            errors.append("preflight.owner_after_min must be a non-negative number")
    s = cfg.get("stale_after_min", 30)
    if isinstance(s, bool) or not isinstance(s, (int, float)) or s < 0:
        errors.append("stale_after_min must be a non-negative number")
    return errors


def task_type_for(kind: str | None = None, explicit: str | None = None,
                  cfg: dict | None = None) -> str | None:
    """Structural mapping: explicit task type wins, else kind_task_type[kind], else None."""
    if explicit:
        return explicit
    if kind and cfg:
        return (cfg.get("kind_task_type") or {}).get(kind)
    return None


def model_for_pool(cfg: dict, pool: str | None, task_type: str | None = None,
                   *, state_root: Path | None = None, user_root: Path | None = None,
                   adapters: Path | None = None,
                   include_auto: bool = True, include_user: bool = True) -> str:
    """Configured model for `pool` and `task_type`.

    Precedence: explicit `task_models[task_type]` > resolved `task_tiers[task_type]` > `model`.
    """
    if not pool:
        return ""
    pcfg = (cfg.get("pools") or {}).get(pool)
    if not isinstance(pcfg, dict):
        return ""
    tm = pcfg.get("task_models")
    if task_type and isinstance(tm, dict):
        picked = tm.get(task_type)
        if isinstance(picked, str) and picked:
            return picked
    ttm = pcfg.get("task_tiers")
    host = pcfg.get("host")
    if task_type and isinstance(ttm, dict) and isinstance(host, str) and host:
        spec = ttm.get(task_type)
        if isinstance(spec, str) and spec.strip():
            return _model_tiers.resolve(
                host, spec,
                state_root=state_root,
                user_root=user_root,
                adapters_root=adapters,
                include_auto=include_auto,
                include_user=include_user,
            )["model"]
    model = pcfg.get("model")
    return model if isinstance(model, str) else ""


def model_candidates_for_pool(cfg: dict, pool: str | None, task_type: str | None = None,
                              *, state_root: Path | None = None, user_root: Path | None = None,
                              adapters: Path | None = None,
                              exclude_models: set[str] | list[str] | tuple[str, ...] = ()) -> list[str]:
    """Ordered, deduplicated candidate model IDs for `pool` and `task_type`.

    Tries the effective configured model first, then unbinding the auto-refresh layer
    (`include_auto=False`), then the pool's base `model`, excluding any model in `exclude_models`.
    """
    if not pool:
        return []
    pcfg = (cfg.get("pools") or {}).get(pool)
    if not isinstance(pcfg, dict):
        return []
    excluded = {m for m in exclude_models if isinstance(m, str)}
    candidates: list[str] = []

    def _add(val: str | None) -> None:
        if isinstance(val, str) and val and val not in excluded and val not in candidates:
            candidates.append(val)

    for include_auto in (True, False):
        try:
            _add(model_for_pool(
                cfg, pool, task_type,
                state_root=state_root, user_root=user_root, adapters=adapters,
                include_auto=include_auto, include_user=True,
            ))
        except _model_tiers.ModelTierError:
            continue
    _add(pcfg.get("model"))
    return candidates


def _parse(ts: str | None) -> datetime.datetime | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        d = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=datetime.timezone.utc)


def _field(b, name):
    return b.get(name) if isinstance(b, dict) else getattr(b, name, None)


def _bucket(buckets, pool: str, window: str):
    for b in buckets or []:
        if _field(b, "pool") == pool and _field(b, "window") == window:
            return b
    return None


def _is_fresh(b, now: datetime.datetime, stale_s: float) -> bool:
    rt = _parse(_field(b, "read_at"))
    return b is not None and rt is not None and (now - rt).total_seconds() <= stale_s


def as_utc(now: datetime.datetime | None) -> datetime.datetime:
    """Aware UTC clock: None is the current time, a naive value is taken as UTC."""
    if now is None:
        return datetime.datetime.now(datetime.timezone.utc)
    return now if now.tzinfo else now.replace(tzinfo=datetime.timezone.utc)


def _view(b, now: datetime.datetime, stale_s: float) -> dict | None:
    """Normalised bucket: a window whose reset time has passed counts as refreshed (remaining 1.0)."""
    if b is None:
        return None
    try:
        rem = min(1.0, max(0.0, float(_field(b, "remaining_fraction"))))
    except (TypeError, ValueError):
        return None
    reset = _parse(_field(b, "reset_at"))
    refreshed = reset is not None and reset <= now
    if refreshed:
        rem, reset = 1.0, None
    return {"remaining": rem, "reset": reset, "refreshed": refreshed, "fresh": _is_fresh(b, now, stale_s)}


def _blocks(v: dict | None, reserve: float) -> bool:
    """Hard cap: applies while the reset is in the future, however old the reading; with no
    known reset only a fresh reading counts."""
    if v is None or (v["reset"] is None and not v["fresh"]):
        return False
    return v["remaining"] - reserve <= EPSILON


def _pace(v: dict | None, reserve: float, now: datetime.datetime) -> float | None:
    """Weekly pace score = (remaining - reserve) - time_to_reset / 7d; None when not scoreable.

    A refreshed window has just started, so its time to reset is a full week. Remaining quota
    only falls until the reset, so a stale reading with a future reset is an upper bound and
    still scores. A missing reading, or one with no known reset, is neutral.
    """
    if v is None:
        return None
    if v["refreshed"]:
        ttr = WEEK_S
    elif v["reset"] is not None:
        ttr = max(0.0, (v["reset"] - now).total_seconds())
    else:
        return None
    return (v["remaining"] - reserve) - ttr / WEEK_S


def _circuit_breaker(name: str, health: dict | None, cfg: dict, now: datetime.datetime) -> dict | None:
    """Active backoff/circuit-breaker view for `pool:<name>`, or None when disabled, healthy or expired."""
    if not (cfg.get("preflight") or {}).get("enabled", True) or not isinstance(health, dict):
        return None
    rec = health.get(f"pool:{name}")
    if not isinstance(rec, dict):
        return None
    until = _parse(rec.get("until"))
    if until is None or until <= now:
        return None
    return {
        "open": True,
        "kind": rec.get("kind"),
        "cause": rec.get("cause"),
        "source": rec.get("source"),
        "model": rec.get("model"),
        "failures": rec.get("failures"),
        "since": rec.get("since"),
        "last": rec.get("last"),
        "until": rec.get("until"),
    }


def pool_summary(name: str, buckets, cfg: dict, now: datetime.datetime | None = None,
                 *, health: dict | None = None) -> dict:
    """Read-only view of one pool: its buckets, reserve, weekly pace surplus, stale flag and circuit breaker."""
    now = as_utc(now)
    pool = (cfg.get("pools") or {}).get(name) or {}
    stale_s = float(cfg.get("stale_after_min", 30)) * 60
    reserve = float(pool.get("reserve_weekly", 0) or 0)
    rows = []
    for b in buckets or []:
        if _field(b, "pool") != name:
            continue
        v = _view(b, now, stale_s)
        rows.append({"window": _field(b, "window"),
                     "remaining_fraction": v["remaining"] if v else _field(b, "remaining_fraction"),
                     "refreshed": bool(v and v["refreshed"]),
                     "reset_at": _field(b, "reset_at"), "read_at": _field(b, "read_at"),
                     "stale": not _is_fresh(b, now, stale_s)})
    surplus = _pace(_view(_bucket(buckets, name, "weekly"), now, stale_s), reserve, now)
    return {"host": pool.get("host"), "enabled": bool(pool.get("enabled", True)), "reserve_weekly": reserve,
            "buckets": rows, "pace_surplus": None if surplus is None else round(surplus, 6),
            "stale": not rows or all(r["stale"] for r in rows),
            "circuit_breaker": _circuit_breaker(name, health, cfg, now)}


def select_pool(task_type: str, buckets, cfg: dict, impl_host: str | None = None,
                now: datetime.datetime | None = None, *, errors=None, exclude=()) -> dict:
    """Pick a pool at task start. Pure: returns pool, host, reason, rejected, scores.

    With `balancing.enabled` false (the default) nothing is scored: the pool marked `primary`
    (else the first candidate) is returned, reason "balancing disabled", and capped pools are
    listed under `capped` only.

    Buckets are normalised first (a passed reset means remaining 1.0). Hard caps (5h exhausted,
    weekly remaining at or below the reserve) apply while the reset is in the future, however
    old the reading; a missing reading or unknown reset gives a neutral pace score. When nothing is eligible, pool
    is None and `earliest_reset` (ISO or None) is the earliest, over pools, of the time each
    pool is unblocked (the latest of its own blocking resets).
    """
    now = as_utc(now)
    pools = cfg.get("pools") or {}
    stale_s = float(cfg.get("stale_after_min", 30)) * 60
    rejected: list[dict] = []
    scores: dict[str, float] = {}
    pool_resets: list[datetime.datetime] = []

    candidates = [p for p in (cfg.get("task_types") or {}).get(task_type, [])
                  if p in pools and pools[p].get("enabled", True)]
    if not candidates:
        return {"pool": None, "host": None, "reason": f"no pools configured for task type {task_type!r}",
                "rejected": [], "scores": {}, "earliest_reset": None}
    notes: list[str] = []
    if task_type == "review" and cfg.get("cross_host_review", False) and impl_host:
        kept = [p for p in candidates if pools[p].get("host") != impl_host]
        if kept:
            rejected += [{"pool": p, "reason": f"cross-host review: same host as implementer ({impl_host})"}
                         for p in candidates if p not in kept]
            candidates = kept
        else:
            notes.append(f"cross-host review impossible, only {impl_host} pools available; fell back")

    def caps(name: str) -> tuple[list[str], list[datetime.datetime | None], dict | None]:
        reserve = float(pools[name].get("reserve_weekly", 0) or 0)
        h5 = _view(_bucket(buckets, name, "5h"), now, stale_s)
        wk = _view(_bucket(buckets, name, "weekly"), now, stale_s)
        reasons: list[str] = []
        blocking: list[datetime.datetime | None] = []
        if _blocks(h5, 0.0):
            reasons.append("5h window exhausted")
            blocking.append(h5["reset"])
        if _blocks(wk, reserve):
            reasons.append(f"weekly remaining {wk['remaining']:.2f} at or below reserve {reserve:.2f}")
            blocking.append(wk["reset"])
        return reasons, blocking, wk

    if not (cfg.get("balancing") or {}).get("enabled", False):
        # Balancing is off: no quota-based choice. Prefer candidates not in `exclude`
        # (falling back to all enabled candidates only when every pool was excluded),
        # picking the primary pool else the first candidate.
        pool_list = [p for p in candidates if p not in exclude] or candidates
        best = next((p for p in pool_list if pools[p].get("primary")), pool_list[0])
        capped = [{"pool": n, "reason": "; ".join(caps(n)[0])} for n in candidates if caps(n)[0]]
        reason = "balancing disabled" + ("; " + "; ".join(notes) if notes else "")
        return {"pool": best, "host": pools[best].get("host"), "reason": reason,
                "rejected": rejected, "capped": capped, "scores": {}}

    eligible: list[str] = []
    known: set[str] = set()
    for name in candidates:
        if name in exclude or name in (errors or {}):
            reason = "already attempted" if name in exclude else "quota probe failed"
            rejected.append({"pool": name, "reason": reason})
            continue
        reserve = float(pools[name].get("reserve_weekly", 0) or 0)
        reasons, blocking, wk = caps(name)
        if reasons:
            rejected.append({"pool": name, "reason": "; ".join(reasons)})
            if all(r is not None for r in blocking):
                pool_resets.append(max(blocking))
            continue
        h5 = _view(_bucket(buckets, name, "5h"), now, stale_s)
        if any(v and (v["fresh"] or v["reset"] or v["refreshed"]) for v in (wk, h5)):
            known.add(name)
        score = _pace(wk, reserve, now)
        scores[name] = round(score or 0.0, 6)
        eligible.append(name)

    if not eligible:
        er = min(pool_resets).isoformat().replace("+00:00", "Z") if pool_resets else None
        reason = "no eligible pool; wait for earliest reset" if er else "no eligible pool; reset time unknown"
        return {"pool": None, "host": None, "reason": reason,
                "rejected": rejected, "scores": scores, "earliest_reset": er}
    best = max(eligible, key=lambda n: (n in known, scores[n]))
    reason = f"highest weekly pace surplus ({scores[best]:+.3f})" if len(eligible) > 1 else "only eligible pool"
    if known and len(known) < len(eligible):
        reason = "known quota preferred; " + reason
    if notes:
        reason += "; " + "; ".join(notes)
    return {"pool": best, "host": pools[best].get("host"), "reason": reason,
            "rejected": rejected, "scores": scores}
