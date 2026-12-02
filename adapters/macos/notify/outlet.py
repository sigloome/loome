"""macOS desktop-notification HITL outlet (optional; only used when named in `outlets`).

`send(item, config)` shows a notification with the item title and a `hitl answer <id>` hint
through `osascript`. Failures come back as a receipt with `ok: false`; nothing raises.

Python standard library only.
"""

from __future__ import annotations

import subprocess
from typing import Any

OUTLET = "macos-notify"
TIMEOUT = 15
MAX_LEN = 200


def quote(text: Any) -> str:
    """An AppleScript string literal: backslash and double quote escaped, control chars flattened."""
    flat = "".join(" " if (ord(ch) < 32 or ord(ch) == 127) else ch for ch in str(text or ""))
    flat = flat[:MAX_LEN]
    return '"' + flat.replace("\\", "\\\\").replace('"', '\\"') + '"'


def build_script(item: dict[str, Any]) -> str:
    choices = " | ".join(item.get("choices") or [])
    hint = f"hitl answer {item.get('id')}" + (f" <{choices}>" if choices else " <text>")
    return f"display notification {quote(hint)} with title {quote(item.get('title'))}"


def send(item: dict[str, Any], config: dict[str, Any] | None = None) -> dict[str, Any]:
    script = build_script(item)
    try:
        proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=TIMEOUT)
    except Exception as exc:  # noqa: BLE001 - never raise from an outlet
        return {"ok": False, "outlet": OUTLET, "error": str(exc)}
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit status {proc.returncode}").strip()
        return {"ok": False, "outlet": OUTLET, "error": detail}
    return {"ok": True, "outlet": OUTLET}
