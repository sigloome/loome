"""Vendor-neutral model tier registry (standard library only; no host-specific names).

Maps abstract capability tiers (`s`, `m`, `l`, `xl`) combined with independent effort
(`low`, `medium`, `high`, `xhigh`) as `<tier>:<effort>` to host-specific model IDs.

Resolution layers (lowest to highest precedence):
1. Adapter default: `adapters/<host>/model-tiers.json`
2. Auto-refresh layer: `<state-root>/model-tiers/auto.json` (written by verified refreshes)
3. User pinned layer: `<user-root>/model-tiers.json` (or `$LOOME_MODEL_TIERS_USER`); skipped by auto-refresh
"""

from __future__ import annotations

import copy
import datetime as dt
import fcntl
import json
import os
import re
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

TIERS: tuple[str, ...] = ("s", "m", "l", "xl")
EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh")
DEFAULT_EFFORT_BY_TIER: dict[str, str] = {
    "s": "low",
    "m": "medium",
    "l": "high",
    "xl": "high",
}

SCHEMA_VERSION = 1
CONFIG_LIMIT = 64 * 1024
HISTORY_LIMIT = 4 * 1024 * 1024
_HOST_RE = re.compile(r"^[a-z0-9-]+$")
_SPEC_RE = re.compile(r"^([a-z0-9]+)(?::([a-z0-9]+))?$")
_SEMANTIC_FIELDS: tuple[str, ...] = ("model", "default_effort", "role_alias", "efforts")


class ModelTierError(ValueError):
    """Structured error raised by model-tier operations."""

    def __init__(self, message: str, code: str = "invalid", **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.extra = extra


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_host(host: str | None) -> bool:
    return bool(host and _HOST_RE.match(host))


def _default_adapters_root() -> Path:
    env = os.environ.get("LOOME_ADAPTERS_ROOT")
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[2] / "adapters"


def _default_user_path(user_root: Path | None = None) -> Path:
    if user_root is not None:
        return Path(user_root) / "model-tiers.json"
    env = os.environ.get("LOOME_MODEL_TIERS_USER")
    if env:
        return Path(env)
    return Path.home() / ".loome" / "user" / "model-tiers.json"


def _default_state_dir(state_root: Path | None = None) -> Path | None:
    if state_root is not None:
        return Path(state_root) / "model-tiers"
    env = os.environ.get("LOOME_STATE_ROOT")
    if env:
        return Path(env) / "model-tiers"
    local = Path.home() / ".loome" / "local"
    if local.is_dir():
        return local / "model-tiers"
    return None


def _read_json_safe(path: Path, *, limit: int = CONFIG_LIMIT) -> dict[str, Any] | None:
    """Read a JSON object without following symlinks on the file or its ancestors."""
    try:
        _reject_symlink_ancestors(path)
        if not path.is_file():
            return None
        with path.open("rb") as fh:
            raw = fh.read(limit + 1)
        if len(raw) > limit:
            return None
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _reject_symlink_ancestors(path: Path) -> None:
    for ancestor in (path, path.parent, path.parent.parent):
        if ancestor.is_symlink():
            raise ModelTierError(f"refusing to write through symlinked path: {ancestor}", "usage")


@contextmanager
def _file_lock(lock_path: Path):
    _reject_symlink_ancestors(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.parent.is_symlink() or lock_path.is_symlink():
        raise ModelTierError(f"refusing to write through symlinked path: {lock_path}", "usage")
    fd = os.open(str(lock_path), os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    _reject_symlink_ancestors(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink() or path.is_symlink():
        raise ModelTierError(f"refusing to write through symlinked path: {path}", "usage")
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    try:
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _open_jsonl_append(path: Path):
    """Validate symlink safety and open `path` for append without following a symlink."""
    _reject_symlink_ancestors(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink() or path.is_symlink():
        raise ModelTierError(f"refusing to write through symlinked path: {path}", "usage")
    flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags, 0o600)
    except OSError as exc:
        raise ModelTierError(f"cannot open history file {path}: {exc}", "usage") from exc
    return os.fdopen(fd, "a", encoding="utf-8")


def _append_jsonl(path: Path, entry: dict[str, Any]) -> None:
    with _open_jsonl_append(path) as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _read_jsonl(path: Path, *, limit: int = HISTORY_LIMIT) -> list[dict[str, Any]]:
    try:
        if path.is_symlink() or path.parent.is_symlink() or path.parent.parent.is_symlink() or not path.is_file():
            return []
        with path.open("rb") as fh:
            raw = fh.read(limit + 1)
        if len(raw) > limit:
            return []
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    out: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def parse_tier_spec(spec: str) -> tuple[str, str | None]:
    """Parse `<tier>` or `<tier>:<effort>` into `(tier, effort_or_none)`."""
    if not isinstance(spec, str):
        raise ModelTierError(f"tier spec must be a string, got {type(spec).__name__}", "usage")
    cleaned = spec.strip().lower()
    m = _SPEC_RE.match(cleaned)
    if not m:
        raise ModelTierError(
            f"invalid tier spec {spec!r}; expected <tier> or <tier>:<effort>",
            "usage",
        )
    tier, effort = m.group(1), m.group(2)
    if tier not in TIERS:
        raise ModelTierError(
            f"unknown tier {tier!r}; expected one of: {', '.join(TIERS)}",
            "usage",
        )
    if effort is not None and effort not in EFFORTS:
        raise ModelTierError(
            f"unknown effort {effort!r}; expected one of: {', '.join(EFFORTS)}",
            "usage",
        )
    return tier, effort


def format_tier_spec(tier: str, effort: str | None = None) -> str:
    """Format canonical `<tier>:<effort>` (or bare `<tier>` when effort is None)."""
    t, _ = parse_tier_spec(tier)
    if effort is None:
        return t
    e = effort.strip().lower()
    if e not in EFFORTS:
        raise ModelTierError(
            f"unknown effort {effort!r}; expected one of: {', '.join(EFFORTS)}",
            "usage",
        )
    return f"{t}:{e}"


def load_adapter_manifest(host: str, adapters_root: Path | None = None) -> dict[str, Any] | None:
    """Load `adapters/<host>/model-tiers.json`, guarding against traversal and symlinks."""
    if not _safe_host(host):
        return None
    root = adapters_root if adapters_root is not None else _default_adapters_root()
    adapters_dir = root
    path = adapters_dir / host / "model-tiers.json"
    if any(p.is_symlink() for p in (adapters_dir, path.parent, path)):
        return None
    return _read_json_safe(path)


def discover_hosts(adapters_root: Path | None = None) -> list[str]:
    """List hosts that provide `adapters/<host>/model-tiers.json`."""
    root = adapters_root if adapters_root is not None else _default_adapters_root()
    if root.is_symlink() or not root.is_dir():
        return []
    hosts: list[str] = []
    for path in sorted(root.glob("*/model-tiers.json")):
        host = path.parent.name
        if _safe_host(host) and not path.is_symlink() and not path.parent.is_symlink():
            hosts.append(host)
    return hosts


def load_auto_layer(state_root: Path | None = None) -> dict[str, Any]:
    sdir = _default_state_dir(state_root)
    if sdir is None:
        return {"schema": SCHEMA_VERSION, "hosts": {}}
    data = _read_json_safe(sdir / "auto.json")
    if not data or not isinstance(data.get("hosts"), dict):
        return {"schema": SCHEMA_VERSION, "hosts": {}}
    return data


def load_user_layer(user_root: Path | None = None) -> dict[str, Any]:
    path = _default_user_path(user_root)
    data = _read_json_safe(path)
    if not data or not isinstance(data.get("hosts"), dict):
        return {"schema": SCHEMA_VERSION, "hosts": {}}
    return data


def _validate_tier_entry(
    entry: Any,
    *,
    context: str = "tier entry",
    allow_metadata: bool = False,
) -> dict[str, Any]:
    """Validate and normalize a tier entry (`model`, `default_effort`, `role_alias`, `efforts`)."""
    if isinstance(entry, str):
        if not entry.strip():
            raise ModelTierError(f"invalid model {entry!r} in {context}; expected non-empty string", "usage")
        return {"model": entry.strip()}
    if not isinstance(entry, dict):
        raise ModelTierError(f"tier entry must be an object or string in {context}, got {type(entry).__name__}", "usage")
    allowed = set(_SEMANTIC_FIELDS)
    if allow_metadata:
        allowed |= {"updated_at", "sources", "pinned_at", "reason"}
    unknown = set(entry.keys()) - allowed
    if unknown:
        raise ModelTierError(
            f"unknown key(s) {', '.join(sorted(unknown))} in {context}",
            "usage",
        )
    out = copy.deepcopy(entry)
    if "model" in out:
        m = out["model"]
        if not isinstance(m, str) or not m.strip():
            raise ModelTierError(f"invalid model {m!r} in {context}; expected non-empty string", "usage")
        out["model"] = m.strip()
    if "role_alias" in out:
        ra = out["role_alias"]
        if not isinstance(ra, str) or not ra.strip():
            raise ModelTierError(f"invalid role_alias {ra!r} in {context}; expected non-empty string", "usage")
        out["role_alias"] = ra.strip()
    if "default_effort" in out:
        de = out["default_effort"]
        if not isinstance(de, str) or de.strip().lower() not in EFFORTS:
            raise ModelTierError(
                f"invalid default_effort {de!r} in {context}; expected one of: {', '.join(EFFORTS)}",
                "usage",
            )
        out["default_effort"] = de.strip().lower()
    if "efforts" in out:
        raw_eff = out["efforts"]
        if not isinstance(raw_eff, dict):
            raise ModelTierError(f"invalid efforts map in {context}; expected object", "usage")
        clean_eff: dict[str, str] = {}
        for k, v in raw_eff.items():
            if not isinstance(k, str) or k.strip().lower() not in EFFORTS:
                raise ModelTierError(
                    f"invalid effort key {k!r} in {context}; expected one of: {', '.join(EFFORTS)}",
                    "usage",
                )
            if not isinstance(v, str) or not v.strip():
                raise ModelTierError(f"invalid model for effort {k!r} in {context}", "usage")
            clean_eff[k.strip().lower()] = v.strip()
        out["efforts"] = clean_eff
    return out


def _normalize_tier_entry(entry: Any) -> dict[str, Any]:
    if isinstance(entry, str):
        return {"model": entry.strip()}
    if isinstance(entry, dict):
        out = copy.deepcopy(entry)
        if "model" in out and isinstance(out["model"], str):
            out["model"] = out["model"].strip()
        if "efforts" in out and isinstance(out["efforts"], dict):
            out["efforts"] = {
                str(k).strip().lower(): str(v).strip()
                for k, v in out["efforts"].items()
                if isinstance(k, str) and isinstance(v, str) and v.strip()
            }
        return out
    raise ModelTierError(f"tier entry must be an object or string, got {type(entry).__name__}", "usage")


def _merge_tier_entry(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    over_model = over.get("model")
    base_model = base.get("model")
    if isinstance(over_model, str) and over_model and over_model != base_model:
        # Override sets a new model: drop stale effort->model mappings from the lower layer;
        # if the override supplies its own efforts, they are set below.
        out.pop("efforts", None)
    for k, v in over.items():
        if k == "efforts" and isinstance(v, dict):
            merged_eff = dict(out.get("efforts") or {}) if isinstance(out.get("efforts"), dict) else {}
            merged_eff.update(v)
            out["efforts"] = merged_eff
        else:
            out[k] = copy.deepcopy(v)
    return out


def get_effective_registry(
    host: str,
    *,
    state_root: Path | None = None,
    user_root: Path | None = None,
    adapters_root: Path | None = None,
    include_auto: bool = True,
    include_user: bool = True,
) -> dict[str, Any] | None:
    """Merge adapter default < auto-refresh < user pinned overrides for `host`."""
    manifest = load_adapter_manifest(host, adapters_root=adapters_root)
    if manifest is None:
        return None
    raw_tiers = manifest.get("tiers")
    if not isinstance(raw_tiers, dict):
        return {
            "schema": SCHEMA_VERSION,
            "host": host,
            "tiers": {},
            "task_tiers": {},
            "default_tier": "",
            "hint": manifest.get("hint") if isinstance(manifest.get("hint"), str) else "",
            "vendor_policy": manifest.get("vendor_policy") if isinstance(manifest.get("vendor_policy"), str) else "",
            "auto_updated_at": None,
            "pinned_tiers": [],
        }

    default_tiers: dict[str, dict[str, Any]] = {}
    tiers: dict[str, dict[str, Any]] = {}
    for tk, tv in raw_tiers.items():
        if tk not in TIERS:
            continue
        entry = _normalize_tier_entry(tv)
        entry["source"] = "default"
        entry["pinned"] = False
        default_tiers[tk] = entry
        tiers[tk] = copy.deepcopy(entry)

    auto_updated_at = None
    if include_auto:
        auto_data = load_auto_layer(state_root=state_root)
        auto_host = (auto_data.get("hosts") or {}).get(host) if isinstance(auto_data.get("hosts"), dict) else None
        if isinstance(auto_host, dict):
            auto_updated_at = auto_host.get("updated_at")
            auto_tiers = auto_host.get("tiers")
            if isinstance(auto_tiers, dict):
                for tk, tv in auto_tiers.items():
                    if tk not in TIERS:
                        continue
                    try:
                        over = _validate_tier_entry(tv, context=f"auto[{host}:{tk}]", allow_metadata=True)
                    except ModelTierError:
                        continue
                    merged = _merge_tier_entry(tiers.get(tk, {}), over)
                    merged["source"] = "auto"
                    merged["pinned"] = False
                    tiers[tk] = merged

    pinned_tiers: list[str] = []
    if include_user:
        user_data = load_user_layer(user_root=user_root)
        user_host = (user_data.get("hosts") or {}).get(host) if isinstance(user_data.get("hosts"), dict) else None
        if isinstance(user_host, dict):
            pinned = user_host.get("pinned")
            if isinstance(pinned, dict):
                for tk, tv in pinned.items():
                    if tk not in TIERS:
                        continue
                    try:
                        over = _validate_tier_entry(tv, context=f"pinned[{host}:{tk}]", allow_metadata=True)
                    except ModelTierError:
                        continue
                    merged = _merge_tier_entry(default_tiers.get(tk, {}), over)
                    merged["source"] = "pinned"
                    merged["pinned"] = True
                    tiers[tk] = merged
                    pinned_tiers.append(tk)

    task_tiers = manifest.get("task_tiers") if isinstance(manifest.get("task_tiers"), dict) else {}
    return {
        "schema": SCHEMA_VERSION,
        "host": host,
        "tiers": tiers,
        "task_tiers": {str(k): str(v) for k, v in task_tiers.items() if isinstance(k, str) and isinstance(v, str)},
        "default_tier": manifest.get("default_tier") if isinstance(manifest.get("default_tier"), str) else "m:medium",
        "vendor_policy": manifest.get("vendor_policy") if isinstance(manifest.get("vendor_policy"), str) else "",
        "hint": manifest.get("hint") if isinstance(manifest.get("hint"), str) else "",
        "auto_updated_at": auto_updated_at,
        "pinned_tiers": sorted(pinned_tiers),
    }


def resolve(
    host: str,
    spec: str,
    *,
    state_root: Path | None = None,
    user_root: Path | None = None,
    adapters_root: Path | None = None,
    include_auto: bool = True,
    include_user: bool = True,
) -> dict[str, Any]:
    """Resolve `<tier>[:<effort>]` for `host` to a concrete model entry."""
    tier, explicit_effort = parse_tier_spec(spec)
    reg = get_effective_registry(
        host,
        state_root=state_root,
        user_root=user_root,
        adapters_root=adapters_root,
        include_auto=include_auto,
        include_user=include_user,
    )
    if reg is None or not reg.get("tiers"):
        raise ModelTierError(f"no structured model-tiers registry for host {host!r}", "not_found")
    entry = reg["tiers"].get(tier)
    if not isinstance(entry, dict):
        raise ModelTierError(f"host {host!r} has no mapping for tier {tier!r}", "not_found")

    effort = explicit_effort or str(entry.get("default_effort") or DEFAULT_EFFORT_BY_TIER.get(tier, "medium"))
    base_model = str(entry.get("model") or "").strip()
    efforts_map = entry.get("efforts") if isinstance(entry.get("efforts"), dict) else {}
    concrete_model = str(efforts_map.get(effort) or base_model).strip()
    if not concrete_model:
        raise ModelTierError(f"host {host!r} tier {tier!r} has no concrete model configured", "not_found")

    return {
        "host": host,
        "spec": format_tier_spec(tier, effort),
        "tier": tier,
        "effort": effort,
        "model": concrete_model,
        "base_model": base_model or concrete_model,
        "role_alias": entry.get("role_alias"),
        "source": entry.get("source", "default"),
        "pinned": bool(entry.get("pinned", False)),
    }


def format_hint(
    host: str,
    *,
    state_root: Path | None = None,
    user_root: Path | None = None,
    adapters_root: Path | None = None,
) -> str | None:
    """Compact one-line `SessionStart` summary for `host`, built from effective layers."""
    reg = get_effective_registry(
        host,
        state_root=state_root,
        user_root=user_root,
        adapters_root=adapters_root,
    )
    if reg is None:
        return None
    tiers = reg.get("tiers") or {}
    if not tiers:
        hint = reg.get("hint")
        return hint.strip() if isinstance(hint, str) and hint.strip() else None

    parts: list[str] = []
    for tier in TIERS:
        entry = tiers.get(tier)
        if not isinstance(entry, dict):
            continue
        base = str(entry.get("model") or "").strip()
        eff_map = entry.get("efforts") if isinstance(entry.get("efforts"), dict) else {}
        def_eff = str(entry.get("default_effort") or DEFAULT_EFFORT_BY_TIER.get(tier, "medium"))
        display = base or str(eff_map.get(def_eff) or "").strip()
        if not display:
            continue
        alias = entry.get("role_alias")
        suffix = f" ({alias})" if isinstance(alias, str) and alias.strip() else ""
        pin = " [pinned]" if entry.get("pinned") else ""
        parts.append(f"{tier}->{display}{suffix}{pin}")
    if not parts:
        hint = reg.get("hint")
        return hint.strip() if isinstance(hint, str) and hint.strip() else None

    summary = f"{', '.join(parts)} (<tier>:<effort>)"
    vendor_policy = reg.get("vendor_policy")
    if isinstance(vendor_policy, str) and vendor_policy.strip():
        return f"{vendor_policy.strip()}: {summary}"
    return summary


def pin_tier(
    host: str,
    tier: str,
    model: str,
    *,
    default_effort: str | None = None,
    efforts: dict[str, str] | None = None,
    reason: str = "",
    user_root: Path | None = None,
    adapters_root: Path | None = None,
) -> dict[str, Any]:
    """Pin a host tier in the user layer so auto-refresh never overwrites it."""
    if not _safe_host(host):
        raise ModelTierError(f"invalid host {host!r}", "usage")
    if load_adapter_manifest(host, adapters_root=adapters_root) is None:
        raise ModelTierError(f"unknown host {host!r} (missing adapters/{host}/model-tiers.json)", "not_found")
    t, spec_eff = parse_tier_spec(tier)
    if not isinstance(model, str) or not model.strip():
        raise ModelTierError("model must be a non-empty string", "usage")
    path = _default_user_path(user_root)
    entry: dict[str, Any] = {
        "model": model.strip(),
        "pinned_at": _utc_now(),
    }
    eff = default_effort or spec_eff
    if eff is not None:
        if eff not in EFFORTS:
            raise ModelTierError(f"unknown effort {eff!r}; expected one of: {', '.join(EFFORTS)}", "usage")
        entry["default_effort"] = eff
    if efforts:
        clean_effs: dict[str, str] = {}
        for k, v in efforts.items():
            if k not in EFFORTS or not isinstance(v, str) or not v.strip():
                raise ModelTierError(f"invalid effort mapping {k!r}: {v!r}", "usage")
            clean_effs[k] = v.strip()
        entry["efforts"] = clean_effs
    if reason:
        entry["reason"] = reason
    with _file_lock(path.with_suffix(".lock")):
        data = load_user_layer(user_root=user_root)
        hosts = data.setdefault("hosts", {})
        h_obj = hosts.setdefault(host, {})
        pinned = h_obj.setdefault("pinned", {})
        pinned[t] = entry
        data["schema"] = SCHEMA_VERSION
        _atomic_write_json(path, data)
    return {"host": host, "tier": t, "pinned": entry, "path": str(path)}


def unpin_tier(
    host: str,
    tier: str,
    *,
    user_root: Path | None = None,
) -> dict[str, Any]:
    """Remove a user pin for a host tier."""
    if not _safe_host(host):
        raise ModelTierError(f"invalid host {host!r}", "usage")
    t, _ = parse_tier_spec(tier)
    path = _default_user_path(user_root)
    removed = None
    with _file_lock(path.with_suffix(".lock")):
        data = load_user_layer(user_root=user_root)
        hosts = data.get("hosts") or {}
        h_obj = hosts.get(host) if isinstance(hosts, dict) else None
        pinned = h_obj.get("pinned") if isinstance(h_obj, dict) else None
        if isinstance(pinned, dict) and t in pinned:
            removed = pinned.pop(t)
            if not pinned:
                h_obj.pop("pinned", None)
            if not h_obj:
                hosts.pop(host, None)
            _atomic_write_json(path, data)
    return {"host": host, "tier": t, "removed": removed is not None, "path": str(path)}


def apply_refresh(
    state_root: Path,
    host: str,
    updates: dict[str, Any],
    *,
    available_models: set[str] | list[str] | tuple[str, ...] | None = None,
    preflight_fn: Callable[[str, str, str], dict[str, Any] | bool] | None = None,
    reason: str = "",
    sources: list[str] | tuple[str, ...] = (),
    user_root: Path | None = None,
    adapters_root: Path | None = None,
) -> dict[str, Any]:
    """Validate and apply an auto-refresh update for `host`, skipping user-pinned tiers.

    If `available_models` is supplied, every candidate model ID must exist in it.
    If `preflight_fn` is supplied, every candidate model ID must pass smoke preflight.
    On failure, nothing is written to `auto.json`.
    """
    if not _safe_host(host):
        raise ModelTierError(f"invalid host {host!r}", "usage")
    if not isinstance(updates, dict) or not updates:
        raise ModelTierError("refresh updates must be a non-empty object", "usage")

    reg = get_effective_registry(
        host,
        state_root=state_root,
        user_root=user_root,
        adapters_root=adapters_root,
    )
    if reg is None:
        raise ModelTierError(f"unknown host {host!r} (missing adapters/{host}/model-tiers.json)", "not_found")

    pinned_set = set(reg.get("pinned_tiers") or ())
    skipped_pinned: list[str] = []
    candidates: dict[str, dict[str, Any]] = {}
    seen_tiers: set[str] = set()
    for raw_tier, raw_entry in updates.items():
        tier, _ = parse_tier_spec(raw_tier)
        if tier in seen_tiers:
            raise ModelTierError(
                f"duplicate canonical tier {tier!r} in updates (key {raw_tier!r})",
                "invalid",
            )
        seen_tiers.add(tier)
        if tier in pinned_set:
            skipped_pinned.append(tier)
            continue
        candidates[tier] = _validate_tier_entry(raw_entry, context=f"{host}:{tier}")

    if not candidates:
        return {
            "ok": True,
            "host": host,
            "applied": {},
            "skipped_pinned": sorted(skipped_pinned),
            "unchanged": [],
            "history_id": None,
            "rollback_cmd": None,
            "notification": None,
        }

    # Check candidate model IDs against local CLI availability when provided.
    avail = set(available_models) if available_models is not None else None
    preflight_results: dict[str, Any] = {}
    for tier, entry in candidates.items():
        models_to_check: list[str] = []
        if entry.get("model"):
            models_to_check.append(str(entry["model"]))
        if isinstance(entry.get("efforts"), dict):
            models_to_check.extend(str(v) for v in entry["efforts"].values() if v)
        if not models_to_check:
            raise ModelTierError(f"refresh entry for {host}:{tier} has no model ID", "usage")

        if avail is not None:
            missing = [m for m in models_to_check if m not in avail]
            if missing:
                raise ModelTierError(
                    f"model(s) not available on host {host!r} for tier {tier!r}: {', '.join(missing)}",
                    "model_unavailable",
                    host=host,
                    tier=tier,
                    missing=missing,
                )

        if preflight_fn is not None:
            seen: set[str] = set()
            for model_id in models_to_check:
                if model_id in seen:
                    continue
                seen.add(model_id)
                res = preflight_fn(host, tier, model_id)
                ok = bool(res) if isinstance(res, bool) else bool(res.get("ok"))
                preflight_results[f"{tier}:{model_id}"] = res if isinstance(res, dict) else {"ok": ok}
                if not ok:
                    cause = res.get("cause", "preflight_failed") if isinstance(res, dict) else "preflight_failed"
                    raise ModelTierError(
                        f"smoke preflight failed for {host} tier {tier} model {model_id}: {cause}",
                        "preflight_failed",
                        host=host,
                        tier=tier,
                        model=model_id,
                        preflight=preflight_results,
                    )

    sdir = _default_state_dir(state_root)
    if sdir is None:
        raise ModelTierError("state_root could not be resolved", "usage")
    default_reg = get_effective_registry(
        host,
        state_root=state_root,
        user_root=user_root,
        adapters_root=adapters_root,
        include_auto=False,
        include_user=False,
    )
    default_tiers = (default_reg or {}).get("tiers") or {}

    with _file_lock(sdir / ".lock"):
        reg = get_effective_registry(
            host,
            state_root=state_root,
            user_root=user_root,
            adapters_root=adapters_root,
        ) or reg
        pinned_set = set(reg.get("pinned_tiers") or ())
        auto_data = load_auto_layer(state_root=state_root)
        hosts = auto_data.setdefault("hosts", {})
        prev_host_obj = copy.deepcopy(hosts.get(host))
        new_host_obj = copy.deepcopy(prev_host_obj) if isinstance(prev_host_obj, dict) else {"tiers": {}}
        new_tiers = new_host_obj.setdefault("tiers", {})

        applied: dict[str, dict[str, Any]] = {}
        unchanged: list[str] = []
        now = _utc_now()
        for tier, entry in candidates.items():
            if tier in pinned_set:
                if tier not in skipped_pinned:
                    skipped_pinned.append(tier)
                continue
            cur = reg["tiers"].get(tier, {})
            prev_auto_entry = new_tiers.get(tier)
            prior_auto_semantic: dict[str, Any] = {}
            if isinstance(prev_auto_entry, dict):
                try:
                    validated_prev = _validate_tier_entry(
                        prev_auto_entry, context=f"auto[{host}:{tier}]", allow_metadata=True,
                    )
                    prior_auto_semantic = {k: v for k, v in validated_prev.items() if k in _SEMANTIC_FIELDS}
                except ModelTierError:
                    prior_auto_semantic = {}
            stored = _merge_tier_entry(prior_auto_semantic, entry)
            merged_cand = _merge_tier_entry(default_tiers.get(tier, {}), stored)
            cur_cmp = {k: (cur.get(k) or None) for k in _SEMANTIC_FIELDS}
            cand_cmp = {k: (merged_cand.get(k) or None) for k in _SEMANTIC_FIELDS}
            if cur_cmp == cand_cmp:
                unchanged.append(tier)
                continue
            applied[tier] = {
                "from": cur.get("model"),
                "to": merged_cand.get("model"),
                "from_efforts": cur.get("efforts"),
                "to_efforts": merged_cand.get("efforts"),
                "from_default_effort": cur.get("default_effort"),
                "to_default_effort": merged_cand.get("default_effort"),
                "from_role_alias": cur.get("role_alias"),
                "to_role_alias": merged_cand.get("role_alias"),
            }
            stored["updated_at"] = now
            if sources:
                stored["sources"] = list(sources)
            new_tiers[tier] = stored

        if not applied:
            return {
                "ok": True,
                "host": host,
                "applied": {},
                "skipped_pinned": sorted(skipped_pinned),
                "unchanged": sorted(unchanged),
                "history_id": None,
                "rollback_cmd": None,
                "preflight": preflight_results,
                "notification": None,
            }

        new_host_obj["updated_at"] = now
        if sources:
            new_host_obj["sources"] = list(sources)
        if reason:
            new_host_obj["reason"] = reason
        hosts[host] = new_host_obj
        auto_data["schema"] = SCHEMA_VERSION

        history_id = f"mt-{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"
        rollback_cmd = f"python3 -B ~/.loome/core/delivery-workflow/delivery.py model-tiers rollback --host {host} --id {history_id}"
        summary_parts = [f"{t}: {c.get('from')} -> {c.get('to')}" for t, c in sorted(applied.items())]
        notification = {
            "title": f"Model tiers refreshed ({host})",
            "body": ", ".join(summary_parts) + (f" (skipped pinned: {', '.join(sorted(skipped_pinned))})" if skipped_pinned else ""),
            "rollback_cmd": rollback_cmd,
        }
        record = {
            "id": history_id,
            "at": now,
            "host": host,
            "actor": "agent",
            "reason": reason,
            "sources": list(sources),
            "changed_tiers": applied,
            "skipped_pinned": sorted(skipped_pinned),
            "prev_auto_host": prev_host_obj,
            "new_auto_host": copy.deepcopy(new_host_obj),
            "preflight": preflight_results,
        }
        with _open_jsonl_append(sdir / "history.jsonl") as hist_fh:
            _atomic_write_json(sdir / "auto.json", auto_data)
            hist_fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    return {
        "ok": True,
        "host": host,
        "applied": applied,
        "skipped_pinned": sorted(skipped_pinned),
        "unchanged": sorted(unchanged),
        "history_id": history_id,
        "rollback_cmd": rollback_cmd,
        "preflight": preflight_results,
        "notification": notification,
    }


def list_history(
    state_root: Path,
    *,
    host: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ModelTierError(f"limit must be >= 1, got {limit!r}", "usage")
    sdir = _default_state_dir(state_root)
    if sdir is None:
        return []
    rows = _read_jsonl(sdir / "history.jsonl")
    if host:
        rows = [r for r in rows if r.get("host") == host]
    rows = rows[-limit:]
    return list(reversed(rows))


def rollback(
    state_root: Path,
    host: str,
    *,
    entry_id: str | None = None,
) -> dict[str, Any]:
    """Roll back the auto-refresh layer for `host` to before `entry_id` (default: latest)."""
    if not _safe_host(host):
        raise ModelTierError(f"invalid host {host!r}", "usage")
    sdir = _default_state_dir(state_root)
    if sdir is None:
        raise ModelTierError("no state root available for rollback", "usage")
    with _file_lock(sdir / ".lock"):
        all_rows = [r for r in _read_jsonl(sdir / "history.jsonl") if r.get("host") == host]
        active_stack: list[dict[str, Any]] = []
        has_refresh = False
        for row in all_rows:
            if row.get("actor") == "rollback" or row.get("kind") == "rollback":
                tid = row.get("rolled_back_id")
                idx = next((i for i, r in enumerate(active_stack) if r.get("id") == tid), None)
                if idx is not None:
                    del active_stack[idx:]
            else:
                has_refresh = True
                active_stack.append(row)
        if not has_refresh:
            raise ModelTierError(f"no refresh history found for host {host!r}", "not_found")
        if entry_id:
            target = next((r for r in active_stack if r.get("id") == entry_id), None)
            if target is None:
                raise ModelTierError(
                    f"history entry {entry_id!r} not found or already rolled back for host {host!r}",
                    "not_found",
                )
        else:
            if not active_stack:
                raise ModelTierError(f"no refresh history left to roll back for host {host!r}", "not_found")
            target = active_stack[-1]

        auto_data = load_auto_layer(state_root=state_root)
        hosts = auto_data.setdefault("hosts", {})
        prev_current = copy.deepcopy(hosts.get(host))
        restore_obj = target.get("prev_auto_host")
        if isinstance(restore_obj, dict):
            hosts[host] = copy.deepcopy(restore_obj)
        else:
            hosts.pop(host, None)
        auto_data["schema"] = SCHEMA_VERSION

        now = _utc_now()
        rb_id = f"rb-{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"
        record = {
            "id": rb_id,
            "at": now,
            "host": host,
            "actor": "rollback",
            "rolled_back_id": target.get("id"),
            "prev_auto_host": prev_current,
            "new_auto_host": copy.deepcopy(restore_obj),
        }
        with _open_jsonl_append(sdir / "history.jsonl") as hist_fh:
            _atomic_write_json(sdir / "auto.json", auto_data)
            hist_fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    return {
        "ok": True,
        "host": host,
        "rolled_back_id": target.get("id"),
        "history_id": rb_id,
        "restored": restore_obj,
    }
