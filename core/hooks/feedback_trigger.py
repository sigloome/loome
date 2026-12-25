#!/usr/bin/env python3
"""Completion trigger: after an agent finishes a turn, start a background `feedback reconcile --notify`.

Registered on the common `stop` event. It never blocks or fails the turn and prints nothing: the
turn only pays for a few file reads, because the ~70 s reconcile runs detached.

Skips silently when: no project config, no stage in `suggest`/`enforce` (PS-1), environment bot/cloud,
`sessions` consent off, or the host says the stop hook is already active.

Debounce (per project, in `<state-root>/feedback/`): a non-blocking flock on `trigger-<id>.lock` allows
one run at a time (the detached child inherits the locked descriptor and holds it until it exits), and
`trigger-<id>.json` holds the start time of the last run; no new run starts within
`delivery.pipeline.trigger.min_interval_minutes` (default 30) of it.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None

HERE = Path(__file__).resolve().parent
CORE = HERE.parent
INSTALL_ROOT = CORE.parent
DELIVERY_DIR = CORE / "delivery-workflow"
for _p in (DELIVERY_DIR, HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

DEFAULT_MIN_INTERVAL_MINUTES = 30


def _project_config(cwd: str, core: Path) -> Path | None:
    """The project's `project.json` the way `session_rules.feedback_notice` finds it, or None."""
    import session_rules  # noqa: PLC0415

    top, _, cfg_dir = session_rules._project(cwd)
    if top is None:
        return None
    cfg = (cfg_dir or top / ".loome" / "config") / "project.json"
    if any(p.is_symlink() for p in (cfg.parent.parent, cfg.parent, cfg)) or not cfg.is_file():
        return None
    return cfg


def _project_root(cwd: str, cfg: Path) -> Path:
    import session_rules  # noqa: PLC0415

    top = session_rules.project_root(cwd)[0]
    return (top or cfg.parents[2]).resolve()


def decide(cwd: str, *, core: Path = CORE, user_root: Path | None = None) -> dict | None:
    """Return {"config": Path, "project": str, "min_interval_minutes": int} when a run is wanted, else None."""
    import pipeline as pipeline_mod  # noqa: PLC0415
    import signals as signals_mod  # noqa: PLC0415

    install = core.parent
    uroot = user_root if user_root is not None else Path(os.path.expanduser("~")) / ".loome"
    if signals_mod.is_autopilot_worktree_path(cwd):
        return None
    cfg = _project_config(cwd, core)
    if cfg is None:
        return None
    if not signals_mod.sessions_consent_allowed(install_root=install, user_root=uroot):
        return None  # PV-1 consent off, or bot/cloud (PV-6)
    raw = json.loads(cfg.read_text(encoding="utf-8"))
    delivery = raw.get("delivery") if isinstance(raw, dict) else None
    proj_pipe = delivery.get("pipeline") if isinstance(delivery, dict) else None
    person_pipe, env_name, _, _ = pipeline_mod.load_person_layer(uroot)
    if env_name in ("bot", "cloud"):
        return None
    resolved = pipeline_mod.resolve(proj_pipe if isinstance(proj_pipe, dict) else None, person_pipe,
                                    env_name=env_name)
    if not any(st["mode"] in ("suggest", "enforce") for st in resolved["stages"].values()):
        return None
    minutes = (resolved.get("trigger") or {}).get("min_interval_minutes", DEFAULT_MIN_INTERVAL_MINUTES)
    return {
        "config": cfg,
        "project": str(signals_mod.resolve_canonical_repo_root(_project_root(cwd, cfg))),
        "min_interval_minutes": minutes,
    }


def _state_root(install: Path) -> Path:
    import signal_hook  # noqa: PLC0415

    return signal_hook._resolve_state_root(install)


def child_argv(config: Path) -> list[str]:
    return [sys.executable, "-B", str(DELIVERY_DIR / "delivery.py"), "--config", str(config),
            "feedback", "reconcile", "--notify"]


def _status_path(state_root: Path, project: str) -> Path:
    tag = hashlib.sha256(project.encode("utf-8")).hexdigest()[:16]
    return state_root / "feedback" / f"trigger-{tag}.status.json"


def _spawn(config: Path, state_root: Path, lock_fd: int, project: str | None = None) -> None:
    """Start the reconcile detached, through this script's `--run` mode, which records how it ended.

    The wrapper inherits (and so keeps) the lock descriptor until the reconcile exits.
    """
    env = dict(os.environ, LOOME_STATE_ROOT=str(state_root))
    proj_key = project
    if not proj_key:
        import signals as signals_mod  # noqa: PLC0415

        proj_key = str(signals_mod.resolve_canonical_repo_root(config.parents[2]))
    status = _status_path(state_root, proj_key)
    subprocess.Popen(
        [sys.executable, "-B", str(Path(__file__).resolve()), "--run", str(status), "--", *child_argv(config)],
        cwd=str(config.parents[2]), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True, pass_fds=(lock_fd,),
    )


def run_and_record(status: Path, argv: list[str]) -> int:
    """Run `argv`, then write `{finished_at, exit_code, stderr_tail}` (redacted, 0600) to `status`."""
    import signals as signals_mod  # noqa: PLC0415

    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                              text=True, errors="replace")
        code, tail = proc.returncode, (proc.stderr or "")[-600:]
    except OSError as exc:
        code, tail = 127, str(exc)[-600:]
    doc = {"finished_at": time.time(), "exit_code": code, "stderr_tail": signals_mod.redact(tail, 600)}
    try:
        signals_mod._write_atomic(status, json.dumps(doc, ensure_ascii=False) + "\n", mode=0o600)
    except Exception:  # noqa: BLE001 - recording is best effort
        pass
    return code


def start_if_due(plan: dict, state_root: Path, *, now: float | None = None, spawn=_spawn) -> str:
    """Apply the debounce and spawn. Returns "started", "running" (lock held) or "recent" (interval not over)."""
    if fcntl is None:  # pragma: no cover
        return "unsupported"
    import signals as signals_mod  # noqa: PLC0415

    fdir = signals_mod.feedback_dir(state_root)
    if fdir.is_symlink():
        return "unsafe"
    signals_mod._ensure_private_dir(fdir)
    tag = hashlib.sha256(plan["project"].encode("utf-8")).hexdigest()[:16]
    lock_path = fdir / f"trigger-{tag}.lock"
    stamp_path = fdir / f"trigger-{tag}.json"
    if lock_path.is_symlink() or stamp_path.is_symlink():
        return "unsafe"
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return "running"
        ts = time.time() if now is None else now
        last = 0.0
        try:
            last = float(json.loads(stamp_path.read_text(encoding="utf-8")).get("started_at") or 0)
        except (OSError, ValueError, AttributeError):
            pass
        if ts - last < plan["min_interval_minutes"] * 60:
            return "recent"
        signals_mod._write_atomic(stamp_path, json.dumps({"started_at": ts, "project": plan["project"]}) + "\n",
                                  mode=0o600)
        if spawn is _spawn:
            spawn(plan["config"], state_root, fd, plan["project"])
        else:
            spawn(plan["config"], state_root, fd)
        return "started"
    finally:
        os.close(fd)  # the child's inherited copy keeps the lock until it exits


def handle(payload: dict, *, core: Path = CORE, user_root: Path | None = None, spawn=_spawn,
           now: float | None = None) -> str:
    if not isinstance(payload, dict) or payload.get("stop_hook_active"):
        return "skipped"
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) and payload["cwd"].strip() else os.getcwd()
    plan = decide(cwd, core=core, user_root=user_root)
    if plan is None:
        return "skipped"
    return start_if_due(plan, _state_root(core.parent), now=now, spawn=spawn)


def main() -> int:
    if len(sys.argv) > 3 and sys.argv[1] == "--run" and sys.argv[3] == "--":
        run_and_record(Path(sys.argv[2]), sys.argv[4:])
        return 0
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        handle(payload)
    except Exception:  # noqa: BLE001 - the completion trigger must never block or fail a turn
        pass
    return 0


if __name__ == "__main__":
    import hook_timing

    # `--run` is the detached reconcile that the hook spawns; it is long by design, so only the
    # hook path is timed (timing it would feed every reconcile back into the next one).
    sys.exit(main() if "--run" in sys.argv[1:] else hook_timing.run("feedback_trigger", main))
