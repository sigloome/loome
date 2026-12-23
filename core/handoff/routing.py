"""Channel-agnostic HITL routing, identity alias resolution, and anti-fatigue rules.

Determines who to contact and on which surface when work needs human input,
while enforcing trust-zone boundaries (local confirmation and admin approvals
never route to external group channels) and quiet-hour/cooldown throttling.

Tool-agnostic; Python standard library only.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import tempfile
from pathlib import Path
from typing import Any

HITL_TYPES = (
    "clarification",
    "triage_decision",
    "code_review",
    "permission_admin",
    "outbound_confirm",
    "acceptance_release",
)
TRUST_ZONES = ("public_oss", "internal_git", "internal_im")
URGENCIES = ("immediate", "normal", "digest")
LOCAL_ONLY_HITL_TYPES = frozenset({"permission_admin", "outbound_confirm"})

DEFAULT_ROUTES: dict[str, dict[str, Any]] = {
    "clarification": {
        "role": "reporter",
        "surface": "origin_channel",
        "fallback": ["owner_dm", "local_queue"],
        "trust_zone": "internal_im",
        "requires_confirm": True,
    },
    "triage_decision": {
        "role": "owner",
        "surface": "interactive_or_dm",
        "fallback": ["local_queue"],
        "trust_zone": "internal_im",
        "requires_confirm": False,
    },
    "code_review": {
        "role": "reviewer",
        "surface": "git_review",
        "fallback": ["owner_dm", "local_queue"],
        "trust_zone": "internal_git",
        "requires_confirm": True,
    },
    "permission_admin": {
        "role": "owner",
        "surface": "local_interactive",
        "fallback": ["owner_dm", "local_queue"],
        "trust_zone": "internal_im",
        "requires_confirm": False,
    },
    "outbound_confirm": {
        "role": "owner",
        "surface": "local_interactive",
        "fallback": ["owner_dm", "local_queue"],
        "trust_zone": "internal_im",
        "requires_confirm": False,
    },
    "acceptance_release": {
        "role": "reporter_and_owner",
        "surface": "origin_channel",
        "fallback": ["owner_dm", "local_queue"],
        "trust_zone": "internal_im",
        "requires_confirm": True,
    },
}


class RoutingError(ValueError):
    def __init__(self, message: str, code: str = "invalid"):
        super().__init__(message)
        self.code = code


def identities_path(state_root: Path) -> Path:
    return Path(state_root) / "identities.json"


def cooldowns_path(state_root: Path) -> Path:
    return Path(state_root) / "handoff" / "cooldowns.json"


def _reject_symlink(path: Path) -> None:
    if path.is_symlink():
        raise RoutingError(f"{path}: refusing to traverse or modify symlink")


def load_identities(state_root: Path | None) -> dict[str, dict[str, Any]]:
    """Load private local identity alias map from `<state-root>/identities.json`."""
    if state_root is None:
        return {}
    path = identities_path(state_root)
    _reject_symlink(path)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RoutingError(f"cannot read identities map {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise RoutingError(f"identities map {path} must be a JSON object")
    out: dict[str, dict[str, Any]] = {}
    for k, v in raw.items():
        if isinstance(k, str) and k.strip() and isinstance(v, dict):
            out[k.strip()] = v
    return out


def canonical_user(name: str | None, identities: dict[str, dict[str, Any]] | None = None) -> str | None:
    """Resolve a username or alias to its canonical username."""
    if not isinstance(name, str) or not name.strip():
        return None
    cleaned = name.strip()
    low = cleaned.lower()
    for canon, spec in (identities or {}).items():
        if canon.lower() == low:
            return canon
        aliases = spec.get("aliases") or []
        if isinstance(aliases, list):
            for alias in aliases:
                if isinstance(alias, str) and alias.strip().lower() == low:
                    return canon
    return cleaned


def resolve_channel_actor(
    username: str | None,
    adapter: str | None = None,
    identities: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Resolve channel addressing details for `username` on `adapter` (or first configured adapter)."""
    canon = canonical_user(username, identities)
    if not canon or not identities:
        return None
    spec = identities.get(canon)
    if not isinstance(spec, dict):
        return None
    channels = spec.get("channels")
    if not isinstance(channels, dict) or not channels:
        return None
    chosen_adapter = adapter if (adapter and adapter in channels) else None
    if chosen_adapter is None and adapter is None:
        chosen_adapter = next(iter(sorted(channels)), None)
    if not chosen_adapter:
        return None
    entry = channels.get(chosen_adapter)
    if not isinstance(entry, dict):
        return None
    return {
        "username": canon,
        "display_name": spec.get("display_name") or canon,
        "adapter": chosen_adapter,
        "actor_id": entry.get("actor_id"),
        "conversation_id": entry.get("conversation_id"),
    }


def _parse_hhmm(value: str) -> int | None:
    if not isinstance(value, str) or ":" not in value:
        return None
    parts = value.strip().split(":")
    if len(parts) != 2:
        return None
    try:
        hh, mm = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return hh * 60 + mm


def is_quiet_hours(quiet_cfg: dict[str, Any] | None, now_dt: dt.datetime | None = None) -> bool:
    """Return True when `now_dt` falls inside configured quiet hours (`start`..`end` HH:MM)."""
    if not isinstance(quiet_cfg, dict):
        return False
    start_m = _parse_hhmm(str(quiet_cfg.get("start") or ""))
    end_m = _parse_hhmm(str(quiet_cfg.get("end") or ""))
    if start_m is None or end_m is None or start_m == end_m:
        return False
    cur = now_dt if now_dt is not None else dt.datetime.now(dt.timezone.utc).astimezone()
    tz_offset = quiet_cfg.get("tz_offset_minutes")
    if isinstance(tz_offset, int) and not isinstance(tz_offset, bool):
        cur = cur.astimezone(dt.timezone(dt.timedelta(minutes=tz_offset)))
    elif cur.tzinfo is not None and now_dt is None:
        cur = cur.astimezone()
    cur_m = cur.hour * 60 + cur.minute
    if start_m < end_m:
        return start_m <= cur_m < end_m
    return cur_m >= start_m or cur_m < end_m


def load_cooldowns(state_root: Path | None) -> dict[str, str]:
    if state_root is None:
        return {}
    path = cooldowns_path(state_root)
    _reject_symlink(path.parent)
    _reject_symlink(path)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(raw, dict) else {}


def record_cooldown(state_root: Path, key: str, now_dt: dt.datetime | None = None) -> None:
    path = cooldowns_path(state_root)
    _reject_symlink(path.parent)
    _reject_symlink(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    lock_file = path.parent / ".cooldowns.lock"
    _reject_symlink(lock_file)
    lfd = os.open(str(lock_file), os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(lfd, fcntl.LOCK_EX)
        data = load_cooldowns(state_root)
        ts = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        data[key] = ts
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".cooldowns.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
    finally:
        try:
            fcntl.flock(lfd, fcntl.LOCK_UN)
        finally:
            os.close(lfd)


def _parse_iso(value: str | None) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=dt.timezone.utc)


def _cooldown_active(
    cooldown_state: dict[str, str] | None,
    key: str,
    cooldown_minutes: int,
    now_dt: dt.datetime | None,
) -> dict[str, Any] | None:
    if not cooldown_state or cooldown_minutes <= 0:
        return None
    prev_iso = cooldown_state.get(key)
    prev_dt = _parse_iso(prev_iso)
    if prev_dt is None:
        return None
    cur = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    until = prev_dt + dt.timedelta(minutes=cooldown_minutes)
    if cur < until:
        return {"last_sent_at": prev_iso, "cooldown_until": until.strftime("%Y-%m-%dT%H:%M:%SZ")}
    return None


def _resolve_recipients(
    role: str,
    roles_cfg: dict[str, Any],
    *,
    work_item: dict[str, Any] | None,
    feedback: dict[str, Any] | None = None,
    repo: str | None,
    identities: dict[str, dict[str, Any]],
) -> list[str]:
    owner = canonical_user(roles_cfg.get("owner"), identities)
    reviewers_map = roles_cfg.get("reviewers") if isinstance(roles_cfg.get("reviewers"), dict) else {}
    reviewer_raw = reviewers_map.get(repo) if repo else None
    if reviewer_raw is None:
        reviewer_raw = roles_cfg.get("default_reviewer") or owner
    reviewers = reviewer_raw if isinstance(reviewer_raw, list) else ([reviewer_raw] if reviewer_raw else [])
    oncall = canonical_user(roles_cfg.get("oncall") or owner, identities)

    origin_src = feedback if isinstance(feedback, dict) and isinstance(feedback.get("channel_origin"), dict) else (work_item or {})
    origin = origin_src.get("channel_origin") if isinstance(origin_src.get("channel_origin"), dict) else {}
    reporter = canonical_user(
        (work_item or {}).get("requester") or (feedback or {}).get("requester") or origin.get("actor_slug"),
        identities,
    )

    raw_list: list[str | None]
    if role == "owner":
        raw_list = [owner]
    elif role == "reviewer":
        raw_list = [canonical_user(r, identities) for r in reviewers] or [owner]
    elif role == "oncall":
        raw_list = [oncall]
    elif role == "reporter":
        raw_list = [reporter] if reporter else [owner]
    elif role == "reporter_and_owner":
        raw_list = [reporter, owner]
    else:
        raw_list = [canonical_user(role, identities)]

    out: list[str] = []
    for u in raw_list:
        if u and u not in out:
            out.append(u)
    return out


def resolve_hitl_route(
    delivery_cfg: dict[str, Any] | None,
    hitl_type: str,
    *,
    work_item: dict[str, Any] | None = None,
    feedback: dict[str, Any] | None = None,
    repo: str | None = None,
    priority: str | None = None,
    identities: dict[str, dict[str, Any]] | None = None,
    interactive_active: bool = False,
    now_dt: dt.datetime | None = None,
    cooldown_state: dict[str, str] | None = None,
    state_root: Path | None = None,
) -> dict[str, Any]:
    """Resolve who to contact, where, fallback chain, and throttling for a HITL type."""
    if hitl_type not in HITL_TYPES:
        raise RoutingError(
            f"unknown hitl_type {hitl_type!r}; expected one of: {', '.join(HITL_TYPES)}",
            "usage",
        )
    cfg = delivery_cfg if isinstance(delivery_cfg, dict) else {}
    roles_cfg = cfg.get("roles") if isinstance(cfg.get("roles"), dict) else {}
    hitl_cfg = cfg.get("hitl") if isinstance(cfg.get("hitl"), dict) else {}
    routes_cfg = hitl_cfg.get("routes") if isinstance(hitl_cfg.get("routes"), dict) else {}

    base = dict(DEFAULT_ROUTES[hitl_type])
    override = routes_cfg.get(hitl_type)
    if isinstance(override, dict):
        for k in ("role", "surface", "fallback", "trust_zone", "requires_confirm"):
            if k in override and override[k] is not None:
                base[k] = override[k]

    id_map = identities if identities is not None else load_identities(state_root)
    effective_repo = repo or ((work_item or {}).get("repos") or [None])[0]
    effective_prio = priority or (work_item or {}).get("priority") or "P2"

    # Hard trust-zone invariant: local confirmation and permission admin NEVER route to external group.
    trust_zone = base.get("trust_zone") if base.get("trust_zone") in TRUST_ZONES else "internal_im"
    trust_zone_enforced = False
    raw_fallback = base.get("fallback") if isinstance(base.get("fallback"), list) else ["local_queue"]
    if hitl_type in LOCAL_ONLY_HITL_TYPES:
        if base.get("role") != "owner":
            base["role"] = "owner"
            trust_zone_enforced = True
        if base.get("surface") not in ("local_interactive", "owner_dm", "local_queue"):
            base["surface"] = "local_interactive"
            trust_zone_enforced = True
        filtered_fb = [s for s in raw_fallback if s in ("local_interactive", "owner_dm", "local_queue")]
        if filtered_fb != raw_fallback:
            trust_zone_enforced = True
        base["fallback"] = filtered_fb or ["owner_dm", "local_queue"]
        base["requires_confirm"] = False
    else:
        base["fallback"] = raw_fallback

    recipients = _resolve_recipients(
        str(base["role"]), roles_cfg, work_item=work_item, feedback=feedback,
        repo=effective_repo, identities=id_map,
    )
    owner = canonical_user(roles_cfg.get("owner"), id_map)
    default_adapter = hitl_cfg.get("default_adapter") if isinstance(hitl_cfg.get("default_adapter"), str) else None
    owner_channel = resolve_channel_actor(owner, default_adapter, id_map)

    origin_src = feedback if isinstance(feedback, dict) and isinstance(feedback.get("channel_origin"), dict) else (work_item or {})
    origin = origin_src.get("channel_origin") if isinstance(origin_src.get("channel_origin"), dict) else None
    has_origin = bool(
        origin and origin.get("adapter") and (origin.get("conversation_id") or origin.get("actor_id"))
    )

    desired_surface = str(base["surface"])
    fallback_chain = list(base.get("fallback") or ["local_queue"])
    candidates = [desired_surface] + [s for s in fallback_chain if s != desired_surface]

    primary_surface = "local_queue"
    target_address: dict[str, Any] | None = None
    fallback_applied = False

    for idx, surface in enumerate(candidates):
        if surface == "local_interactive":
            if interactive_active:
                primary_surface = "local_interactive"
                target_address = {"kind": "local_interactive", "recipients": recipients}
                fallback_applied = idx > 0
                break
            continue
        if surface == "interactive_or_dm":
            if interactive_active:
                primary_surface = "local_interactive"
                target_address = {"kind": "local_interactive", "recipients": recipients}
                fallback_applied = idx > 0
                break
            if owner_channel:
                primary_surface = "owner_dm"
                target_address = {
                    "kind": "dm",
                    "adapter": owner_channel["adapter"],
                    "target": owner_channel.get("actor_id") or owner_channel.get("conversation_id") or owner,
                    "actor_id": owner_channel.get("actor_id"),
                    "conversation_id": owner_channel.get("conversation_id"),
                    "display_name": owner_channel.get("display_name"),
                }
                fallback_applied = idx > 0
                break
            continue
        if surface == "origin_channel":
            if hitl_type in LOCAL_ONLY_HITL_TYPES:
                continue
            if has_origin and origin is not None:
                is_group = origin.get("conversation_type") == "group"
                addr_target = (
                    origin.get("conversation_id") if is_group
                    else (origin.get("actor_id") or origin.get("conversation_id"))
                )
                if addr_target:
                    primary_surface = "origin_channel"
                    target_address = {
                        "kind": "group" if is_group else "dm",
                        "adapter": origin["adapter"],
                        "target": addr_target,
                        "conversation_type": origin.get("conversation_type"),
                        "conversation_id": origin.get("conversation_id"),
                        "reply_to_message_id": origin.get("reply_to_message_id"),
                        "actor_id": origin.get("actor_id"),
                        "actor_slug": origin.get("actor_slug"),
                        "display_name": origin.get("display_name"),
                    }
                    fallback_applied = idx > 0
                    break
            continue
        if surface == "git_review":
            if effective_repo:
                primary_surface = "git_review"
                target_address = {"kind": "git_review", "repo": effective_repo, "reviewers": recipients}
                fallback_applied = idx > 0
                break
            continue
        if surface == "owner_dm":
            if owner_channel:
                primary_surface = "owner_dm"
                target_address = {
                    "kind": "dm",
                    "adapter": owner_channel["adapter"],
                    "target": owner_channel.get("actor_id") or owner_channel.get("conversation_id") or owner,
                    "actor_id": owner_channel.get("actor_id"),
                    "conversation_id": owner_channel.get("conversation_id"),
                    "display_name": owner_channel.get("display_name"),
                }
                fallback_applied = idx > 0
                break
            continue
        if surface == "local_queue":
            primary_surface = "local_queue"
            target_address = {"kind": "local_queue", "recipients": recipients}
            fallback_applied = idx > 0
            break

    if effective_prio == "P0":
        urgency = "immediate"
    elif effective_prio == "P3" and hitl_type in ("triage_decision", "clarification"):
        urgency = "digest"
    else:
        urgency = "normal"

    deferred_reason: str | None = None
    delivery_mode = "ready"
    cooldown_info: dict[str, Any] | None = None

    external_surface = primary_surface not in ("local_interactive", "local_queue")
    if external_surface and urgency != "immediate":
        if is_quiet_hours(hitl_cfg.get("quiet_hours"), now_dt=now_dt):
            deferred_reason = "quiet_hours"
            delivery_mode = "digest"
        else:
            cd_minutes = int(hitl_cfg.get("cooldown_minutes") or 0)
            work_item_key = (work_item or {}).get("_id") or (work_item or {}).get("id") or "global"
            recip_key = ",".join(recipients) or "none"
            cd_key = f"{work_item_key}:{hitl_type}:{recip_key}"
            cd_map = cooldown_state if cooldown_state is not None else load_cooldowns(state_root)
            cooldown_info = _cooldown_active(cd_map, cd_key, cd_minutes, now_dt)
            if cooldown_info is not None:
                deferred_reason = "cooldown"
                delivery_mode = "deferred"
            elif urgency == "digest":
                deferred_reason = "digest_only"
                delivery_mode = "digest"

    requires_confirm = bool(base.get("requires_confirm", True)) if external_surface else False

    res: dict[str, Any] = {
        "hitl_type": hitl_type,
        "target_role": str(base["role"]),
        "recipients": recipients,
        "primary_surface": primary_surface,
        "target_address": target_address,
        "fallback_chain": fallback_chain,
        "fallback_applied": fallback_applied,
        "urgency": urgency,
        "delivery_mode": delivery_mode,
        "deferred_reason": deferred_reason,
        "trust_zone": trust_zone,
        "requires_confirm": requires_confirm,
    }
    if trust_zone_enforced:
        res["trust_zone_enforced"] = True
    if cooldown_info:
        res["cooldown"] = cooldown_info
    if has_origin and hitl_type not in LOCAL_ONLY_HITL_TYPES:
        res["channel_origin"] = origin
    return res
