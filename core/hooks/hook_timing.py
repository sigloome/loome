"""Wall-time measurement for loome hook scripts.

Every hook entry point runs as `sys.exit(hook_timing.run("<hook>", main))`. A run that takes
at least SLOW_SECONDS is appended to the existing feedback signal log (the same consent and
privacy gates as signal_hook.py) as a `tool_error` event with error_class `slow_hook`, so it
groups and shows up like any other signal. Fast runs write nothing and only pay for two clock
reads. Timing never changes the hook's output or exit code and never raises.
"""

from __future__ import annotations

import io
import json
import os
import sys
import time

SLOW_SECONDS = 3.0


def _payload_of(text: str) -> dict:
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def record_slow(name: str, seconds: float, exit_code, payload: dict) -> bool:
    """Append one slow-hook signal. Returns True when an event was written."""
    import signal_hook  # noqa: PLC0415 - imported only on the slow path
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) and payload.get("cwd") else None
    cwd = cwd or os.getcwd()
    root = signal_hook.INSTALL_ROOT
    if signal_hook.session_rules.repo_install_elsewhere(cwd, root / "core"):
        return False
    if not signal_hook._signals_allowed(cwd, install_root=root):
        return False
    event_name = str(payload.get("hook_event_name") or "")
    tool = str(payload.get("tool_name") or "")
    status = exit_code if str(exit_code).startswith("raised ") else f"exit {exit_code}"
    detail = (f"hook {name} took {seconds:.1f}s ({status})"
              + (f" on {event_name}" if event_name else "") + (f" {tool}" if tool else ""))
    event = {
        "host": str(payload.get("host") or os.environ.get("LOOME_HOST") or "unknown"),
        "session": str(payload.get("session_id") or payload.get("sessionId") or "unknown"),
        "repo": signal_hook._repo_name(cwd),
        "kind": "tool_error",
        "features": {"tool": name, "error_class": "slow_hook"},
        "detail": detail,
    }
    signal_hook.sig_mod.append_event(signal_hook._resolve_state_root(root), event)
    return True


def run(name: str, main, *args, read_stdin: bool = True) -> int | None:
    """Run `main(*args)` and record its wall time. Re-raises whatever `main` raises.

    The host's hook JSON is read once up front (to name the tool and session in a slow-run
    signal) and handed back to the hook through a replacement stdin. `read_stdin=False` is for
    entry points that are not always fed JSON, such as `doc_size.py check`.
    """
    text = ""
    if read_stdin and not sys.stdin.isatty():
        try:
            text = sys.stdin.read()
            sys.stdin = io.StringIO(text)
        except (OSError, ValueError):
            text = ""
    start = time.monotonic()
    code = None
    try:
        code = main(*args)
        return code
    except SystemExit as exc:
        code = exc.code
        raise
    except BaseException as exc:
        code = f"raised {type(exc).__name__}"
        raise
    finally:
        elapsed = time.monotonic() - start
        if elapsed >= SLOW_SECONDS:
            try:
                record_slow(name, elapsed, code, _payload_of(text))
            except Exception:  # noqa: BLE001 - timing must never break a hook
                pass
