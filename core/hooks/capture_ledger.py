#!/usr/bin/env python3
"""Decision-capture hooks: append raw user prompts and preceding assistant replies
to `<state-root>/capture/ledger.jsonl` (private, machine-local, 90-day retention).

Modes (argv[1]):
  prompt  - user_prompt_submit hook: captures the user's exact prompt.
  stop    - stop hook: captures last_assistant_message so short answers pair with
            the question they answered without relying on host transcript formats.
  ask     - post_tool_use hook (matcher AskUserQuestion): captures structured
            questions and the user's answer when the host exposes them.

Never runs an LLM, never blocks, never writes outside `<state-root>/capture/`,
and silently exits 0 on malformed input or out-of-scope sessions.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CORE = HERE.parent
INSTALL_ROOT = CORE.parent
DECISIONS_DIR = CORE / "decisions"
for p in (DECISIONS_DIR, HERE):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import ledger as ledger_mod  # noqa: E402
import session_rules  # noqa: E402


def _first_str(payload: dict, *keys: str) -> str:
    for k in keys:
        v = payload.get(k)
        if isinstance(v, str) and v.strip():
            return v
    return ""


def _extract_ask_text(payload: dict) -> tuple[list, str]:
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    questions = tool_input.get("questions") if isinstance(tool_input.get("questions"), list) else []
    resp = payload.get("tool_response")
    if resp is None:
        resp = payload.get("tool_result")
    if isinstance(resp, str):
        return questions, resp.strip()
    if isinstance(resp, dict):
        if isinstance(resp.get("answers"), dict) and resp["answers"]:
            parts = [f"{q}: {a}" for q, a in resp["answers"].items()]
            return questions, "\n".join(parts)
        for key in ("content", "text", "output", "result"):
            val = resp.get(key)
            if isinstance(val, str) and val.strip():
                return questions, val.strip()
    if isinstance(resp, list):
        parts = [
            b.get("text", "") for b in resp
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
        ]
        joined = "\n".join(p for p in parts if p.strip()).strip()
        if joined:
            return questions, joined
    return questions, ""


def handle(mode: str, payload: dict, *, install_root: Path = INSTALL_ROOT,
           state_root: Path | None = None) -> bool:
    """Process one hook payload. Returns True when an entry was appended."""
    if not isinstance(payload, dict):
        return False
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else os.getcwd()
    if session_rules.repo_install_elsewhere(cwd, install_root / "core"):
        return False
    if ledger_mod.is_autopilot_worktree(cwd):
        return False
    if ledger_mod.is_bot_environment(install_root):
        return False
    repo_name, repo_kind = ledger_mod.classify_repo(cwd, install_root)
    capture_all = os.environ.get("LOOME_CAPTURE_ALL_REPOS") == "1"
    if not capture_all and repo_kind not in ledger_mod.IN_SCOPE_REPO_KINDS:
        return False

    source = _first_str(payload, "source")
    questions = None
    if mode == "prompt":
        event = "user_prompt"
        text = _first_str(payload, "prompt", "user_prompt", "message")
        if ledger_mod.is_machine_source(source) or ledger_mod.is_noise(text):
            return False
    elif mode == "stop":
        event = "assistant_stop"
        text = _first_str(payload, "last_assistant_message", "assistant_message", "response")
        if not text or not text.strip():
            return False
        # Trim very large assistant replies to the tail where questions/recommendations live.
        if len(text) > 4000:
            text = text[-4000:]
    elif mode == "ask":
        tool_name = payload.get("tool_name")
        if tool_name and tool_name != "AskUserQuestion":
            return False
        event = "ask_user_question"
        questions, text = _extract_ask_text(payload)
        if not text or ledger_mod.is_machine_source(source) or ledger_mod.is_noise(text):
            return False
    else:
        return False

    ts = _first_str(payload, "timestamp", "ts") or ledger_mod.iso_now()
    session_id = _first_str(payload, "session_id", "sessionId") or "unknown"
    turn_id = _first_str(payload, "turn_id", "turnId", "message_id", "uuid")
    host = _first_str(payload, "host") or os.environ.get("LOOME_HOST") or "unknown"
    entry = {
        "id": ledger_mod.make_entry_id(session_id, turn_id, event, text, ts),
        "event": event,
        "ts": ts,
        "host": host,
        "session_id": session_id,
        "turn_id": turn_id,
        "cwd": cwd,
        "repo": repo_name,
        "repo_kind": repo_kind,
        "text": text,
    }
    if questions:
        entry["questions"] = questions
    if source:
        entry["source"] = source.strip()

    sr = state_root if state_root is not None else ledger_mod.resolve_state_root(install_root)
    ledger_mod.append_entry(sr, entry, retention_days=ledger_mod.retention_days_for(install_root))
    return True


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    mode = argv[0] if argv else ""
    if mode not in ("prompt", "stop", "ask"):
        return 0
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return 0
    try:
        handle(mode, payload)
    except Exception:  # noqa: BLE001 - capture hooks must never break a session
        return 0
    return 0


if __name__ == "__main__":
    import hook_timing

    sys.exit(hook_timing.run("capture_ledger", main))
