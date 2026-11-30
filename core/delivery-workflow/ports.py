"""Ports for local dev servers: declared per service, checked before a server starts.

A project declares in `delivery.ports.services` which ports each of its dev servers may
use (docs/ports.md). `preflight` picks the first free one, refuses when none is free,
and, for a singleton service (one instance per machine, such as a server whose port is
hard-coded elsewhere), also refuses while another session holds its lease. `run` does
the same and then starts the declared command with the port filled in.

Ports are owned: a port number belongs to one service of the project, so two dev
servers of the project can never be told to use the same port.
Python standard library only.
"""

from __future__ import annotations

import errno
import re
import socket
from types import SimpleNamespace

import leases

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
SERVICE_KEYS = {"repo", "ports", "singleton", "lease", "command", "env", "note"}
REF_RE = re.compile(r"\{port(?::([a-z0-9][a-z0-9._-]*))?\}")
PROBE_TIMEOUT_S = 0.2


class PortsError(ValueError):
    """`code`: invalid (config), usage, unknown_service, port_busy, probe_denied,
    lease_held, lease_needed, exec."""

    def __init__(self, message: str, code: str = "invalid", **extra):
        super().__init__(message)
        self.code = code
        self.extra = extra


def load(delivery: dict) -> dict:
    """The validated `delivery.ports` of a project config: {"services": {name: service}}."""
    raw = (delivery or {}).get("ports") or {}
    if not isinstance(raw, dict) or set(raw) - {"services"}:
        raise PortsError("delivery.ports must be an object with only `services`")
    services = raw.get("services") or {}
    if not isinstance(services, dict):
        raise PortsError("delivery.ports.services must map service names to services")
    out, owner = {}, {}
    for name, svc in services.items():
        where = f"delivery.ports.services.{name}"
        if not NAME_RE.match(name):
            raise PortsError(f"{where}: a service name is lower case letters, digits, . _ -")
        if not isinstance(svc, dict):
            raise PortsError(f"{where} must be an object")
        unknown = sorted(set(svc) - SERVICE_KEYS)
        if unknown:
            raise PortsError(f"{where}: unknown keys {', '.join(unknown)} "
                             f"(known: {', '.join(sorted(SERVICE_KEYS))})")
        ports = svc.get("ports")
        if not (isinstance(ports, list) and ports and all(
                isinstance(p, int) and not isinstance(p, bool) and 0 < p < 65536 for p in ports)):
            raise PortsError(f"{where}.ports must be a non-empty list of port numbers")
        if len(set(ports)) != len(ports):
            raise PortsError(f"{where}.ports lists a port twice")
        singleton = svc.get("singleton", False)
        if not isinstance(singleton, bool):
            raise PortsError(f"{where}.singleton must be true or false")
        if singleton and len(ports) != 1:
            raise PortsError(f"{where}: a singleton service has exactly one port")
        if "lease" in svc and not singleton:
            raise PortsError(f"{where}.lease: only a singleton service is guarded by a lease")
        lease = svc.get("lease", f"port-{name}") if singleton else None
        if lease is not None and not (isinstance(lease, str) and NAME_RE.match(lease)):
            raise PortsError(f"{where}.lease must be a lease name (lower case letters, digits, . _ -)")
        command = svc.get("command")
        if command is not None and not (isinstance(command, list) and command
                                        and all(isinstance(w, str) and w for w in command)):
            raise PortsError(f"{where}.command must be a non-empty list of words")
        env = svc.get("env") or {}
        if not (isinstance(env, dict) and all(isinstance(k, str) and isinstance(v, str)
                                              for k, v in env.items())):
            raise PortsError(f"{where}.env must map names to strings")
        for p in ports:
            if p in owner:
                raise PortsError(f"port {p} is declared by both {owner[p]} and {name}; "
                                 f"give each port to one service", port=p)
            owner[p] = name
        out[name] = {"repo": svc.get("repo"), "ports": list(ports), "singleton": singleton,
                     "lease": lease, "command": list(command) if command else None,
                     "env": dict(env), "note": svc.get("note")}
    for name, svc in out.items():
        for word in (svc["command"] or []) + list(svc["env"].values()):
            for ref in REF_RE.findall(word):
                if ref and (ref not in out or not out[ref]["singleton"]):
                    raise PortsError(f"delivery.ports.services.{name}: {{port:{ref}}} must name a "
                                     f"singleton service, whose port is fixed")
    return {"services": out}


def in_use(port: int) -> bool | None:
    """Whether something already listens on the port on this machine (IPv4 or IPv6 loopback).

    True: a loopback connect succeeded, or binding is refused with "address in use".
    False: connects were refused and the port could be bound. None: this process may not
    tell (a sandbox that forbids loopback connections or binding), which is never "free".
    """
    denied = False
    for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as s:
                s.settimeout(PROBE_TIMEOUT_S)
                code = s.connect_ex((host, port))
        except OSError as exc:
            code = exc.errno
        if code == 0:
            return True
        if code in (errno.EPERM, errno.EACCES):
            denied = True
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            # Reuse lets a port in TIME_WAIT after a stop count as free; a live listener
            # still refuses the bind.
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", port))
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            return True
        return None
    return None if denied else False


def _service(spec: dict, name: str) -> dict:
    svc = spec["services"].get(name)
    if svc is None:
        known = ", ".join(sorted(spec["services"])) or "none declared"
        raise PortsError(f"no service {name!r} in delivery.ports.services (known: {known})",
                         "unknown_service")
    return svc


def render(word: str, port: int, spec: dict) -> str:
    """`{port}` is the chosen port; `{port:<service>}` a singleton service's port."""
    def sub(m):
        return str(port if not m.group(1) else spec["services"][m.group(1)]["ports"][0])
    return REF_RE.sub(sub, word)


def listing(spec: dict, probe=in_use) -> list[dict]:
    """Every declared service with its ports and which of them are taken right now."""
    return [{"service": name, "repo": svc["repo"], "singleton": svc["singleton"], "lease": svc["lease"],
             "ports": [{"port": p, "in_use": probe(p)} for p in svc["ports"]], "note": svc["note"]}
            for name, svc in sorted(spec["services"].items())]


def _lease_check(lease_dir, name: str, svc: dict, holder: str | None, must_hold: bool) -> None:
    if lease_dir is None:
        raise PortsError("no lease directory: pass --lease-dir or set LEASE_DIR", "usage")
    who = holder or ""
    try:
        if must_hold:
            leases.run(lease_dir, "held", SimpleNamespace(resource=svc["lease"], holder=who))
        else:
            leases.run(lease_dir, "check", SimpleNamespace(resource=svc["lease"], holder=who))
    except leases.LeaseError as exc:
        if exc.code != "busy":
            raise PortsError(str(exc)) from exc
        if must_hold and not exc.extra.get("holder"):
            raise PortsError(f"{name} is a singleton: take its lease first (`lease acquire {svc['lease']} "
                             f"--holder <you> --task <task>`), then start it with the same --holder",
                             "lease_needed", lease=svc["lease"]) from exc
        mine = "" if holder else " (no --holder or $LEASE_HOLDER given; if that is you, pass it)"
        raise PortsError(f"{name} is a singleton and its lease {svc['lease']} is held by "
                         f"{exc.extra.get('holder')}{mine}: do not start, stop or restart it; ask the "
                         f"holder, or wait", "lease_held", lease=svc["lease"], **exc.extra) from exc


def preflight(spec: dict, name: str, holder: str | None, lease_dir, probe=in_use,
              must_hold: bool = False) -> dict:
    """The port a new instance of the service may use, or PortsError when it must not start.

    `must_hold` (for `run`): a singleton starts only for the holder of its live lease, so two
    sessions cannot both pass the check and start it."""
    svc = _service(spec, name)
    if svc["lease"]:
        _lease_check(lease_dir, name, svc, holder, must_hold)
    busy, unknown = [], []
    for port in svc["ports"]:
        state = probe(port)
        if state is None:
            unknown.append(port)
            continue
        if state:
            busy.append(port)
            continue
        return {"service": name, "port": port, "singleton": svc["singleton"], "lease": svc["lease"],
                "url": f"http://localhost:{port}/", "skipped_busy": busy, "skipped_unknown": unknown,
                "command": [render(w, port, spec) for w in svc["command"]] if svc["command"] else None,
                "env": {k: render(v, port, spec) for k, v in svc["env"].items()}}
    if unknown:
        raise PortsError(f"cannot tell whether port(s) {', '.join(map(str, unknown))} are in use from here "
                         f"(loopback connections or binding are not permitted, as in a sandbox); run the "
                         f"preflight where it may connect to loopback ports", "probe_denied",
                         service=name, ports=unknown, busy=busy)
    if svc["singleton"]:
        hint = (f"port {svc['ports'][0]} is in use: if it is {name} already running, use it "
                f"(http://localhost:{svc['ports'][0]}/) instead of starting another; otherwise "
                f"whatever holds the port has to stop first")
    else:
        hint = f"every port declared for {name} is in use ({', '.join(map(str, busy))}); stop one or declare more"
    raise PortsError(hint, "port_busy", service=name, ports=busy)
