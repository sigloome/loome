"""Security posture of an environment profile: permission mode, sandbox, network.

An environment profile (core/environments/<env>.json, or the person layer's
environments/<env>.json) may carry

    "posture": {"permission_mode": "ask" | "accept-edits" | "bypass",
                "sandbox": true | false,
                "network": true | false}

Every key is optional; an absent key leaves the host's own default. Restore
records the posture in local/environment.json and the user install renders it
through each adapter's `posture-host` declaration (render_posture()).

Only an environment profile may loosen the security posture, and only the
`local` one (docs/decisions.md 2026-11-28, config layers): a looser value in any
other environment is refused. Tighter values are allowed everywhere.
"""

from __future__ import annotations

from .common import LoomeError

MODES = ("ask", "accept-edits", "bypass")
KEYS = ("permission_mode", "sandbox", "network")
LOOSEN_ENV = "local"


def loosening(posture: dict) -> list[str]:
    """The settings in posture that are looser than the hosts' defaults."""
    out = []
    if posture.get("permission_mode") in ("accept-edits", "bypass"):
        out.append(f"permission_mode {posture['permission_mode']}")
    if posture.get("sandbox") is False:
        out.append("sandbox false")
    if posture.get("network") is True:
        out.append("network true")
    return out


_STRICT = {"permission_mode": {"ask": 0, "accept-edits": 1, "bypass": 2},
           "sandbox": {True: 0, False: 1}, "network": {False: 0, True: 1}}


def stricter(key: str, a, b):
    """The stricter of two values of one posture key."""
    rank = _STRICT[key]
    return a if rank.get(a, 0) <= rank.get(b, 0) else b


def host_mode(env: dict, adapter: str) -> str | None:
    """The permission mode the restored environment gives this host alone (`hosts.<adapter>.permission_mode`),
    or None: the shared one applies. A malformed record is an error, never the shared mode in silence."""
    hosts = env.get("hosts") or {}
    if not isinstance(hosts, dict):
        raise LoomeError("'hosts' must be an object, one entry per adapter")
    if env.get("env") != LOOSEN_ENV or adapter not in hosts:
        return None
    host = hosts[adapter]
    if not isinstance(host, dict) or host.get("permission_mode", MODES[0]) not in MODES:
        raise LoomeError(f"hosts.{adapter}: permission_mode must be one of {', '.join(MODES)}")
    return host.get("permission_mode")


def check(data, env: str) -> dict:
    """A validated posture (an empty dict when absent); raises LoomeError."""
    if data is None:
        return {}
    where = f"environment {env}: posture"
    if not isinstance(data, dict):
        raise LoomeError(f"{where} must be an object")
    unknown = sorted(set(data) - set(KEYS))
    if unknown:
        raise LoomeError(f"{where}: unknown keys {', '.join(unknown)} (known: {', '.join(KEYS)})")
    if "permission_mode" in data and data["permission_mode"] not in MODES:
        raise LoomeError(f"{where}: permission_mode must be one of {', '.join(MODES)}")
    for k in ("sandbox", "network"):
        if k in data and not isinstance(data[k], bool):
            raise LoomeError(f"{where}: {k} must be true or false")
    loose = loosening(data)
    if loose and env != LOOSEN_ENV:
        raise LoomeError(f"{where}: {', '.join(loose)} loosens the security posture, which only "
                         f"the {LOOSEN_ENV!r} environment may do")
    return dict(data)
