"""Managed macOS launchd lifecycle manager for loome triggers (standard library only).

Discovers, installs, inspects, health-checks, and uninstalls loome-owned LaunchAgents under
`~/Library/LaunchAgents/com.loome.*.plist`, tracking managed entries in
`<state-root>/launchd/managed-agents.json` when a state root is available.

Safety invariants:
- Only operates on labels/files matching the `com.loome.` prefix (`com.loome.*.plist`).
- Never reads, modifies, unloads, or deletes non-loome plists.
- Uses `LOOME_LAUNCHCTL_BIN` (or explicit `launchctl_bin`) when set so tests never touch the
  host's real launchd domain.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import platform
import plistlib
import re
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path
from typing import Any

LABEL_PREFIX = "com.loome."
BOT_LABEL_PREFIX = "com.loome.bot."
DEFAULT_LABEL = "com.loome.autopilot.tick"
LABEL_RE = re.compile(r"^com\.loome\.[A-Za-z0-9][A-Za-z0-9._-]*$")
MANAGED_MARKER = "loome-managed-trigger"
LAUNCHCTL_ENV = "LOOME_LAUNCHCTL_BIN"
DEFAULT_TIMEOUT = 30


def _iso_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def agents_dir(home: str | Path | None = None) -> Path:
    """Return `<home>/Library/LaunchAgents`."""
    base = Path(home).expanduser() if home is not None else Path.home()
    return base / "Library" / "LaunchAgents"


def manifest_path(state_root: str | Path) -> Path:
    """Return `<state-root>/launchd/managed-agents.json`."""
    return Path(state_root).expanduser() / "launchd" / "managed-agents.json"


def _validate_label(label: str) -> str:
    clean = str(label).strip()
    if not LABEL_RE.match(clean):
        raise ValueError(
            f"invalid loome LaunchAgent label {label!r}: must start with {LABEL_PREFIX!r} "
            "and contain only ASCII letters, digits, '.', '_' or '-'"
        )
    return clean


def resolve_launchctl(launchctl_bin: str | Path | None = None) -> str | None:
    """Resolve `launchctl` from explicit path, $LOOME_LAUNCHCTL_BIN, or PATH."""
    if launchctl_bin is not None:
        raw = str(launchctl_bin).strip()
        if not raw:
            return None
        p = Path(raw)
        return str(p) if p.is_file() and os.access(p, os.X_OK) else shutil.which(raw)
    env_bin = os.environ.get(LAUNCHCTL_ENV, "").strip()
    if env_bin:
        p = Path(env_bin)
        return str(p) if p.is_file() and os.access(p, os.X_OK) else shutil.which(env_bin)
    return shutil.which("launchctl")


def gui_domain(uid: int | None = None) -> str:
    """Return the per-user launchd GUI domain (`gui/<uid>`)."""
    resolved = os.getuid() if uid is None else int(uid)
    return f"gui/{resolved}"


def _normalize_host(name: str | None) -> str:
    raw = str(name or "").strip().rstrip(".").lower()
    if raw.endswith(".local"):
        raw = raw[: -len(".local")]
    return raw


def _current_host() -> str:
    raw = os.environ.get("LOOME_HOST", "").strip() or socket.gethostname() or platform.node()
    return _normalize_host(raw)


def _bot_status_for_state_root(state_root: str | Path, *, hostname: str | None = None) -> dict[str, Any]:
    """Evaluate `<state-root>/config/autopilot.json` bot host gate without importing core when standalone."""
    try:
        from core.workflow import autopilot_config  # type: ignore[import-not-found]
        return autopilot_config.bot_status(state_root, hostname=hostname)
    except ImportError:
        pass
    except Exception as exc:  # noqa: BLE001 - fail-closed on invalid config
        host = _normalize_host(hostname) if hostname is not None else _current_host()
        return {"enabled": False, "host": host, "configured_enabled": False, "enabled_hosts": [], "reason": f"invalid_config: {exc}"}

    cfg_path = Path(state_root).expanduser() / "config" / "autopilot.json"
    host = _normalize_host(hostname) if hostname is not None else _current_host()
    if cfg_path.is_symlink() or cfg_path.parent.is_symlink():
        return {"enabled": False, "host": host, "configured_enabled": False, "enabled_hosts": [], "reason": "invalid_config: symlink"}
    if not cfg_path.is_file():
        return {"enabled": False, "host": host, "configured_enabled": False, "enabled_hosts": [], "reason": "disabled_by_default"}
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("must be a JSON object")
        raw_bot = data.get("bot")
        if raw_bot is not None and not isinstance(raw_bot, dict):
            raise ValueError("'bot' must be dict")
        bot_cfg = raw_bot or {}
        if "enabled" in bot_cfg and not isinstance(bot_cfg["enabled"], bool):
            raise ValueError("'bot.enabled' must be bool")
        raw_hosts = bot_cfg.get("enabled_hosts")
        if raw_hosts is not None and (not isinstance(raw_hosts, list) or not all(isinstance(h, str) and h.strip() for h in raw_hosts)):
            raise ValueError("'bot.enabled_hosts' must be a list of non-empty strings")
    except Exception as exc:  # noqa: BLE001 - fail-closed on invalid config
        return {"enabled": False, "host": host, "configured_enabled": False, "enabled_hosts": [], "reason": f"invalid_config: {exc}"}

    configured_enabled = bool(bot_cfg.get("enabled", False))
    hosts = [_normalize_host(h) for h in (raw_hosts or []) if _normalize_host(h)]
    if hosts:
        if host and host in hosts:
            return {"enabled": True, "host": host, "configured_enabled": configured_enabled, "enabled_hosts": hosts, "reason": "enabled_by_host_allowlist"}
        return {"enabled": False, "host": host, "configured_enabled": configured_enabled, "enabled_hosts": hosts, "reason": "disabled_host_not_allowed"}
    if configured_enabled:
        return {"enabled": True, "host": host, "configured_enabled": True, "enabled_hosts": [], "reason": "enabled_by_config"}
    return {"enabled": False, "host": host, "configured_enabled": False, "enabled_hosts": [], "reason": "disabled_by_default"}


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _load_manifest(state_root: str | Path | None) -> dict[str, Any]:
    if state_root is None:
        return {"agents": {}}
    path = manifest_path(state_root)
    if not path.is_file():
        return {"agents": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("agents"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"agents": {}}


def _save_manifest(state_root: str | Path | None, data: dict[str, Any]) -> None:
    if state_root is None:
        return
    path = manifest_path(state_root)
    agents = data.get("agents") or {}
    if not agents:
        path.unlink(missing_ok=True)
        try:
            path.parent.rmdir()
        except OSError:
            pass
        return
    _write_atomic(path, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8"))


def _inject_marker(plist_content: str) -> str:
    if MANAGED_MARKER in plist_content:
        return plist_content
    marker = f"<!-- {MANAGED_MARKER} -->\n"
    idx = plist_content.find("<plist")
    if idx != -1:
        return plist_content[:idx] + marker + plist_content[idx:]
    return marker + plist_content


def _run_launchctl(cmd: list[str], *, timeout: int = DEFAULT_TIMEOUT) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return {"ok": False, "returncode": 127, "error": "launchctl_not_found", "command": cmd}
    except subprocess.TimeoutExpired:
        return {"ok": False, "returncode": 124, "error": f"timeout after {timeout}s", "command": cmd}
    except OSError as exc:
        return {"ok": False, "returncode": 1, "error": str(exc), "command": cmd}
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "command": cmd,
    }


def _extract_missing_targets(plist: dict[str, Any], loome_root: Path | None = None) -> list[str]:
    """Identify missing executable/script targets referenced by a loome LaunchAgent."""
    missing: list[str] = []
    prog_args = plist.get("ProgramArguments")
    if not isinstance(prog_args, list):
        return missing
    root_prefix = str(loome_root.resolve()) if loome_root is not None else None
    for idx, arg in enumerate(prog_args):
        if not isinstance(arg, str) or not arg.startswith("/"):
            continue
        is_first = idx == 0
        is_loome_path = (
            "/.loome/" in arg
            or (root_prefix is not None and (arg == root_prefix or arg.startswith(root_prefix + "/")))
            or arg.endswith((".py", ".sh"))
        )
        if (is_first or is_loome_path) and not Path(arg).exists():
            missing.append(arg)
    return missing


def _inspect_plist(plist_path: Path, *, manifest_agents: dict[str, Any], loome_root: Path | None = None) -> dict[str, Any]:
    stem_label = plist_path.name[:-len(".plist")]
    entry: dict[str, Any] = {
        "label": stem_label,
        "path": str(plist_path),
        "plist": str(plist_path),
        "valid_plist": False,
        "managed": stem_label in manifest_agents,
        "program_arguments": [],
        "working_directory": None,
        "missing_targets": [],
        "error": None,
    }
    try:
        raw_bytes = plist_path.read_bytes()
        text = raw_bytes.decode("utf-8", errors="replace")
        if MANAGED_MARKER in text:
            entry["managed"] = True
        parsed = plistlib.loads(raw_bytes)
    except Exception as exc:  # noqa: BLE001 - report corrupt plists cleanly
        entry["error"] = f"invalid plist: {exc}"
        return entry
    if not isinstance(parsed, dict):
        entry["error"] = "plist root must be a dict"
        return entry
    plist_label = parsed.get("Label")
    if isinstance(plist_label, str) and plist_label.strip():
        entry["label"] = plist_label.strip()
        if entry["label"] in manifest_agents:
            entry["managed"] = True
    entry["valid_plist"] = True
    entry["program_arguments"] = list(parsed.get("ProgramArguments") or [])
    entry["working_directory"] = parsed.get("WorkingDirectory")
    entry["missing_targets"] = _extract_missing_targets(parsed, loome_root=loome_root)
    return entry


def install_agent(
    label: str,
    plist_content: str,
    *,
    home: str | Path | None = None,
    state_root: str | Path | None = None,
    launchctl_bin: str | Path | None = None,
    load: bool = True,
    uid: int | None = None,
) -> dict[str, Any]:
    """Install (and optionally load via launchctl bootstrap) one loome-owned LaunchAgent."""
    clean_label = _validate_label(label)
    try:
        parsed = plistlib.loads(plist_content.encode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"plist_content is not valid XML plist: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("plist_content root must be a dict")
    if parsed.get("Label") != clean_label:
        raise ValueError(f"plist Label {parsed.get('Label')!r} does not match {clean_label!r}")

    if clean_label.startswith(BOT_LABEL_PREFIX) and state_root is not None:
        bstat = _bot_status_for_state_root(state_root)
        if not bstat["enabled"]:
            raise ValueError(
                f"refusing to install {clean_label}: DingTalk bot is disabled on host "
                f"{bstat['host']!r} ({bstat['reason']}). Enable it in "
                "<state-root>/config/autopilot.json via bot.enabled=true or bot.enabled_hosts."
            )

    # Ensure directories referenced by QueueDirectories / StandardOutPath / StandardErrorPath exist.
    qdirs = parsed.get("QueueDirectories")
    if isinstance(qdirs, list):
        for qdir in qdirs:
            if isinstance(qdir, str) and qdir.strip():
                Path(qdir).mkdir(parents=True, exist_ok=True)
    for key in ("StandardOutPath", "StandardErrorPath"):
        log_path = parsed.get(key)
        if isinstance(log_path, str) and log_path.strip():
            Path(log_path).parent.mkdir(parents=True, exist_ok=True)

    dest = agents_dir(home) / f"{clean_label}.plist"
    tagged = _inject_marker(plist_content)
    _write_atomic(dest, tagged.encode("utf-8"))

    manifest = _load_manifest(state_root)
    manifest["agents"][clean_label] = {
        "label": clean_label,
        "plist": str(dest),
        "installed_at": _iso_now(),
    }
    _save_manifest(state_root, manifest)

    actions: list[dict[str, Any]] = []
    loaded = False
    error: str | None = None
    if load:
        ctl = resolve_launchctl(launchctl_bin)
        if not ctl:
            error = "launchctl_not_found"
        else:
            dom = gui_domain(uid)
            # Best-effort bootout first so reinstalling an already-loaded agent is idempotent.
            bootout = _run_launchctl([ctl, "bootout", dom, str(dest)])
            actions.append({"action": "bootout", **bootout})
            bootstrap = _run_launchctl([ctl, "bootstrap", dom, str(dest)])
            actions.append({"action": "bootstrap", **bootstrap})
            if bootstrap["ok"]:
                loaded = True
            else:
                detail = (bootstrap.get("stderr") or bootstrap.get("stdout") or bootstrap.get("error") or "").strip()
                error = detail or f"launchctl bootstrap failed (exit {bootstrap.get('returncode')})"

    return {
        "ok": error is None,
        "label": clean_label,
        "path": str(dest),
        "plist": str(dest),
        "loaded": loaded,
        "actions": actions,
        **({"error": error} if error else {}),
    }


def status_agents(
    home: str | Path | None = None,
    *,
    state_root: str | Path | None = None,
    launchctl_bin: str | Path | None = None,
    check_loaded: bool = False,
    uid: int | None = None,
    loome_root: str | Path | None = None,
) -> dict[str, Any]:
    """List all loome-owned LaunchAgents (`com.loome.*.plist`) under `<home>/Library/LaunchAgents`."""
    adir = agents_dir(home)
    manifest = _load_manifest(state_root)
    manifest_agents = manifest.get("agents") or {}
    root_path = Path(loome_root) if loome_root is not None else None

    agents: list[dict[str, Any]] = []
    if adir.is_dir():
        for path in sorted(adir.iterdir()):
            if not (path.name.startswith(LABEL_PREFIX) and path.name.endswith(".plist")):
                continue
            if not (path.is_file() or path.is_symlink()):
                continue
            info = _inspect_plist(path, manifest_agents=manifest_agents, loome_root=root_path)
            if check_loaded:
                ctl = resolve_launchctl(launchctl_bin)
                if ctl:
                    res = _run_launchctl([ctl, "print", f"{gui_domain(uid)}/{info['label']}"])
                    info["loaded"] = bool(res["ok"])
                else:
                    info["loaded"] = None
            agents.append(info)

    return {
        "agents": agents,
        "triggers": agents,
        "count": len(agents),
        "agents_dir": str(adir),
    }


def uninstall_agents(
    home: str | Path | None = None,
    *,
    label: str | None = None,
    state_root: str | Path | None = None,
    launchctl_bin: str | Path | None = None,
    uid: int | None = None,
) -> dict[str, Any]:
    """Boot out (best-effort) and remove loome-owned `com.loome.*.plist` LaunchAgents.

    Never touches any plist outside the `com.loome.` prefix.
    """
    adir = agents_dir(home)
    adir_res = adir.resolve()
    manifest = _load_manifest(state_root)
    manifest_agents = dict(manifest.get("agents") or {})

    targets: list[tuple[str, Path]] = []
    if label is not None:
        clean_label = _validate_label(label)
        candidate = adir / f"{clean_label}.plist"
        if candidate.is_symlink() or candidate.is_file() or clean_label in manifest_agents:
            targets.append((clean_label, candidate))
    else:
        seen_paths: set[Path] = set()
        if adir.is_dir():
            for path in sorted(adir.iterdir()):
                if not (path.name.startswith(LABEL_PREFIX) and path.name.endswith(".plist")):
                    continue
                if not (path.is_file() or path.is_symlink()):
                    continue
                stem_label = path.name[:-len(".plist")]
                if not LABEL_RE.match(stem_label):
                    continue
                norm = adir_res / path.name
                targets.append((stem_label, path))
                seen_paths.add(norm)
        for mlabel, meta in sorted(manifest_agents.items()):
            mlabel_str = str(mlabel)
            if not LABEL_RE.match(mlabel_str):
                continue
            raw_plist = meta.get("plist") if isinstance(meta, dict) else None
            mpath = (
                Path(raw_plist).expanduser()
                if isinstance(raw_plist, str) and raw_plist.strip()
                else adir / f"{mlabel_str}.plist"
            )
            if not (mpath.name.startswith(LABEL_PREFIX) and mpath.name.endswith(".plist")):
                continue
            if not LABEL_RE.match(mpath.name[:-len(".plist")]):
                continue
            try:
                parent_res = mpath.parent.resolve()
            except OSError:
                continue
            if parent_res != adir_res:
                continue
            norm = parent_res / mpath.name
            if norm not in seen_paths:
                targets.append((mlabel_str, adir / mpath.name))
                seen_paths.add(norm)

    ctl = resolve_launchctl(launchctl_bin) if targets else None
    dom = gui_domain(uid) if (ctl and targets) else None
    removed: list[dict[str, str]] = []
    booted_out: list[dict[str, Any]] = []
    errors: list[str] = []

    for tgt_label, path in targets:
        present = path.is_symlink() or path.is_file()
        if ctl and dom and present:
            res = _run_launchctl([ctl, "bootout", dom, str(path)])
            booted_out.append({
                "label": tgt_label,
                "path": str(path),
                "ok": bool(res["ok"]),
                "returncode": res.get("returncode"),
            })
        if present:
            try:
                path.unlink()
                removed.append({"label": tgt_label, "path": str(path)})
            except OSError as exc:
                errors.append(f"{path}: {exc}")
        manifest_agents.pop(tgt_label, None)

    manifest["agents"] = manifest_agents
    _save_manifest(state_root, manifest)

    return {
        "ok": not errors,
        "removed": removed,
        "booted_out": booted_out,
        "unloaded": booted_out,
        "errors": errors,
    }


# --- Platform-agnostic trigger manager port hooks (called by core/ and install/) ---


def install_trigger(
    job_text: str,
    *,
    home: str | Path | None = None,
    state_root: str | Path | None = None,
    label: str | None = None,
    load: bool = True,
) -> dict[str, Any]:
    """Generic port entry: parse label from rendered job text (if omitted) and install it."""
    if label is None:
        try:
            parsed = plistlib.loads(job_text.encode("utf-8"))
            label = parsed.get("Label") if isinstance(parsed, dict) else None
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"cannot determine trigger label from job text: {exc}") from exc
        if not isinstance(label, str) or not label.strip():
            raise ValueError("rendered trigger job has no Label")
    return install_agent(label, job_text, home=home, state_root=state_root, load=load)


def status_triggers(
    *,
    home: str | Path | None = None,
    state_root: str | Path | None = None,
    loome_root: str | Path | None = None,
) -> dict[str, Any]:
    """Generic port entry: report installed loome triggers for `home`."""
    return status_agents(home=home, state_root=state_root, loome_root=loome_root)


def uninstall_triggers(
    *,
    home: str | Path | None = None,
    state_root: str | Path | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    """Generic port entry: unload and remove loome-owned triggers for `home`."""
    return uninstall_agents(home=home, label=label, state_root=state_root)


def doctor_check(ctx: dict[str, Any]) -> tuple[list[str], list[str], list[str]]:
    """Generic port entry for `loome doctor`: return `(problems, warnings, info)`.

    Flags orphaned/stale loome triggers whose targets no longer exist or whose plist cannot be
    parsed, and reports healthy installed triggers as info lines.
    """
    home = ctx.get("host")
    loome_root = ctx.get("root")
    state_root = ctx.get("state_root")
    status = status_agents(home=home, state_root=state_root, loome_root=loome_root)
    problems: list[str] = []
    warnings: list[str] = []
    info: list[str] = []

    for agent in status["agents"]:
        lbl = agent["label"]
        plist = agent["plist"]
        if not agent["valid_plist"]:
            problems.append(f"stale trigger: {lbl} ({plist}): {agent.get('error') or 'unreadable'}")
            continue
        missing = agent.get("missing_targets") or []
        if missing:
            problems.append(
                f"stale trigger: {lbl} ({plist}): target missing ({', '.join(missing)})"
            )
            continue
        if lbl.startswith(BOT_LABEL_PREFIX) and state_root is not None:
            bstat = _bot_status_for_state_root(state_root)
            if not bstat["enabled"]:
                warnings.append(
                    f"bot trigger {lbl} ({plist}) is installed, but DingTalk bot is disabled on "
                    f"host {bstat['host']!r} ({bstat['reason']})"
                )
        info.append(f"trigger ({lbl}): installed ({plist})")
    return problems, warnings, info
