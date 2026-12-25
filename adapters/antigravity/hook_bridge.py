#!/usr/bin/env python3
"""Antigravity hook bridge: translates Antigravity's hook JSON to/from loome's contract.

Antigravity passes camelCase JSON on stdin (workspacePaths, cwd, lastUserInput,
transcriptPath, toolCall.{name,args}), starts hook processes in the directory
containing hooks.json rather than the session cwd, and expects event-specific
JSON on stdout (injectSteps for SessionStart/PreInvocation, decision/reason
for PreToolUse, {} for PostToolUse, decision/reason for Stop).

This bridge runs the underlying host-neutral loome hook in the session cwd and translates
both directions so core/hooks/ stays free of Antigravity-specific code. Standard library
only.

Usage:
    python3 hook_bridge.py <event|stop-judge> -- <shell command>
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

_NONZERO_EXIT_RE = re.compile(r"(?:^|\n)\s*(?:Command exited with code|Process exited with code|exit code[: ]+)\s*([1-9]\d*)", re.I)
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
_TRANSCRIPT_TAIL_BYTES = 65_536
_MAX_ASSISTANT_TAIL = 4000
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

_EVENT_NAMES = {
    "session_start": "SessionStart",
    "pre_tool_use": "PreToolUse",
    "post_tool_use": "PostToolUse",
    "user_prompt_submit": "UserPromptSubmit",
    "stop": "Stop",
}
_FALLBACK = {
    "pre_tool_use": {"decision": "allow"},
    "stop": {"decision": "stop"},
}


def _file_path(args: dict) -> str:
    for key in ("TargetFile", "AbsolutePath", "Path", "file_path"):
        val = args.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def _translate_ask_args(args: dict) -> dict:
    norm = dict(args)
    raw_q = norm.get("questions")
    if isinstance(raw_q, str) and raw_q.strip().startswith("["):
        try:
            parsed = json.loads(raw_q)
            if isinstance(parsed, list):
                norm["questions"] = parsed
        except ValueError:
            pass
    return norm


def _translate_tool(name: str, args: dict) -> tuple[str, dict]:
    if name == "run_command":
        cmd = args.get("CommandLine")
        return "Bash", {"command": cmd if isinstance(cmd, str) else ""}
    if name in ("write_to_file", "write_file"):
        return "Write", {"file_path": _file_path(args)}
    if name in ("replace_file_content", "edit_file"):
        return "Edit", {"file_path": _file_path(args)}
    if name == "multi_replace_file_content":
        return "MultiEdit", {"file_path": _file_path(args)}
    if name in ("view_file", "read_file"):
        return "Read", {"file_path": _file_path(args)}
    if name in ("ask_question", "AskUserQuestion"):
        return "AskUserQuestion", _translate_ask_args(args)
    return name, dict(args)


def _first_str(payload: dict, *keys: str) -> str:
    for key in keys:
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def _extract_prompt(payload: dict) -> str:
    text = _first_str(payload, "lastUserInput", "prompt", "user_prompt", "userInput", "message")
    if not text:
        return ""
    m = _USER_REQ_RE.search(text)
    if m:
        return m.group(1).strip()
    return text.strip()


def _read_transcript_last_assistant(path_str: str) -> str:
    """Read the current reply only. An older reply must never trigger a continuation."""
    if not isinstance(path_str, str) or not path_str.strip():
        return ""
    path = Path(path_str.strip()).expanduser()
    try:
        if path.is_symlink() or not path.is_file():
            return ""
        fd = os.open(str(path), os.O_RDONLY | _O_NOFOLLOW)
    except OSError:
        return ""
    try:
        with os.fdopen(fd, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - _TRANSCRIPT_TAIL_BYTES)
            fh.seek(start)
            raw = fh.read()
    except OSError:
        return ""
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if start > 0 and lines:
        lines = lines[1:]
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            return ""
        if not isinstance(rec, dict) or rec.get("type") == "USER_INPUT":
            return ""
        if rec.get("type") == "PLANNER_RESPONSE":
            if rec.get("source") != "MODEL" or rec.get("tool_calls"):
                return ""
            content = rec.get("content")
            return content.strip()[-_MAX_ASSISTANT_TAIL:] if isinstance(content, str) else ""
    return ""


def _base_cwd(payload: dict) -> str:
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd:
        return cwd
    paths = payload.get("workspacePaths")
    if isinstance(paths, list) and paths and isinstance(paths[0], str) and paths[0]:
        return paths[0]
    return os.getcwd()


def _session_cwd(event: str, payload: dict) -> str:
    base = _base_cwd(payload)
    if event in ("pre_tool_use", "post_tool_use"):
        # run_command can target a different repo or worktree than the session workspace;
        # resolve relative Cwd against the workspace root (Antigravity starts hooks in hooks.json's dir).
        call = payload.get("toolCall")
        args = call.get("args") if isinstance(call, dict) else None
        tool_cwd = args.get("Cwd") if isinstance(args, dict) else None
        if isinstance(tool_cwd, str) and tool_cwd:
            return tool_cwd if os.path.isabs(tool_cwd) else os.path.normpath(os.path.join(base, tool_cwd))
    return base


def _translate_post_tool_response(payload: dict, tool_name: str, out: dict) -> None:
    """Forward Antigravity PostToolUse error/response fields to loome's standard hook JSON."""
    if payload.get("isError") is True or payload.get("is_error") is True:
        out["is_error"] = True
    err = payload.get("error")
    if isinstance(err, str) and err.strip():
        out["error"] = err
        out["is_error"] = True
    elif isinstance(err, dict) and err:
        msg = err.get("message") or err.get("error")
        out["error"] = str(msg) if msg else json.dumps(err, ensure_ascii=False)
        out["is_error"] = True

    resp = None
    for key in ("toolResponse", "toolResult", "tool_response", "response"):
        if key in payload and payload[key] is not None:
            resp = payload[key]
            break
    if isinstance(resp, dict):
        norm = dict(resp)
        if "isError" in norm and "is_error" not in norm:
            norm["is_error"] = norm["isError"]
        if "exitCode" in norm and "exit_code" not in norm:
            norm["exit_code"] = norm["exitCode"]
        if tool_name == "AskUserQuestion":
            if isinstance(norm.get("answers"), list):
                mapped = {}
                for item in norm["answers"]:
                    if isinstance(item, dict) and item.get("question") and item.get("answer") is not None:
                        mapped[str(item["question"])] = str(item["answer"])
                if mapped:
                    norm["answers"] = mapped
            elif isinstance(norm.get("answer"), str) and norm["answer"].strip():
                norm.setdefault("output", norm["answer"].strip())
        out["tool_response"] = norm
    elif isinstance(resp, list):
        out["tool_response"] = resp
    elif isinstance(resp, str) and resp:
        out["tool_response"] = resp
        if tool_name == "Bash" and _NONZERO_EXIT_RE.search(resp):
            out["is_error"] = True
            # Never slice raw text before signal_hook/signals.redact runs (PV-2).
            out.setdefault("error", resp)

    rc = payload.get("exitCode")
    if rc is None:
        rc = payload.get("exit_code")
    if isinstance(rc, int) and not isinstance(rc, bool) and rc != 0:
        if isinstance(out.get("tool_response"), dict):
            out["tool_response"].setdefault("exit_code", rc)
        else:
            out["tool_response"] = {"exit_code": rc, "output": str(resp or "")}
        if "error" not in out:
            if isinstance(resp, dict):
                detail = resp.get("stderr") or resp.get("output") or resp.get("message") or ""
            else:
                detail = str(resp or "")
            out["error"] = f"exit {rc}: {detail}" if detail else f"exit {rc}"
            out["is_error"] = True


def to_loome_input(event: str, payload: dict) -> tuple[dict, str]:
    """Translate an Antigravity hook stdin payload into loome's standard hook JSON and cwd."""
    cwd = _session_cwd(event, payload)
    out: dict = {"hook_event_name": _EVENT_NAMES.get(event, event), "cwd": cwd, "host": "antigravity"}
    conv_id = payload.get("conversationId") or payload.get("sessionId") or payload.get("session_id")
    if isinstance(conv_id, str) and conv_id.strip():
        out["session_id"] = conv_id.strip()
    ts = _first_str(payload, "timestamp", "ts")
    if ts:
        out["timestamp"] = ts
    turn_id = _first_str(payload, "turnId", "turn_id")
    if turn_id:
        out["turn_id"] = turn_id
    source = _first_str(payload, "source")
    if source:
        out["source"] = source

    if event in ("session_start", "user_prompt_submit", "stop"):
        # Older versions omit the root ID even on subagents. They may still
        # capture turns, but cannot safely drive the parent issue.
        root = payload.get("rootConversationId")
        if not (isinstance(root, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", root)
                and root == payload.get("conversationId")):
            out["stop_ineligible"] = True
        # Zero/false are omitted by some protobuf JSON encoders.
        execution = payload.get("executionNum", 0)
        active = payload.get("continuationActive", payload.get("stop_hook_active", False))
        if type(execution) is not int or execution < 0 or not isinstance(active, bool):
            out["stop_ineligible"] = True

    if event == "user_prompt_submit":
        inv = payload.get("invocationNum", payload.get("invocation_num", 0))
        # PreInvocation runs before every model call, starting at zero.
        # Keep legacy capture of invocation 1 on hosts without root IDs.
        if (type(inv) is int and (inv == 0 or (inv == 1 and not root))
                and active is False and type(execution) is int and execution == 0):
            prompt = _extract_prompt(payload)
            if prompt:
                out["prompt"] = prompt
        if "turn_id" not in out:
            init_steps = payload.get("initialNumSteps")
            if isinstance(init_steps, int) and not isinstance(init_steps, bool):
                out["turn_id"] = f"steps-{init_steps}"
                out["synthetic_turn_id"] = True
    elif event == "stop":
        assistant = _first_str(
            payload, "lastAssistantMessage", "last_assistant_message",
            "assistantMessage", "assistant_message", "response",
        )
        if not assistant:
            tx = _first_str(payload, "transcriptPath", "transcript_path")
            if tx:
                assistant = _read_transcript_last_assistant(tx)
        if assistant:
            out["last_assistant_message"] = (
                assistant[-_MAX_ASSISTANT_TAIL:] if len(assistant) > _MAX_ASSISTANT_TAIL else assistant
            )
        if "executionNum" in payload and type(payload.get("executionNum")) is int and payload["executionNum"] >= 0:
            out["execution_num"] = payload["executionNum"]
        if isinstance(active, bool):
            out["continuation_active"] = active
        if payload.get("terminationReason") == "MAX_FORCED_INVOCATIONS" and not out.get("stop_ineligible"):
            out["host_limit_hit"] = True
        if (payload.get("terminationReason") != "NO_TOOL_CALL" or payload.get("fullyIdle") is not True
                or payload.get("error", "") != ""):
            out["stop_ineligible"] = True
        out["stop_hook_active"] = active is True or (type(execution) is int and execution > 0)
        if "turn_id" not in out:
            exec_num = payload.get("executionNum")
            if isinstance(exec_num, int) and not isinstance(exec_num, bool):
                out["turn_id"] = f"exec-{exec_num}"
                out["synthetic_turn_id"] = True
    elif event in ("pre_tool_use", "post_tool_use"):
        call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
        raw_name = call.get("name") if isinstance(call.get("name"), str) else ""
        raw_args = call.get("args") if isinstance(call.get("args"), dict) else {}
        tool_name, tool_input = _translate_tool(raw_name, raw_args)
        out["tool_name"] = tool_name
        out["tool_input"] = tool_input
        if "turn_id" not in out:
            call_id = call.get("id")
            if isinstance(call_id, str) and call_id.strip():
                out["turn_id"] = call_id.strip()
            else:
                step_idx = payload.get("stepIdx")
                if isinstance(step_idx, int) and not isinstance(step_idx, bool):
                    out["turn_id"] = f"step-{step_idx}"
        if event == "post_tool_use":
            _translate_post_tool_response(payload, tool_name, out)
    return out, cwd


def _parse_json(text: str) -> dict | None:
    text = text.strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def to_antigravity_output(event: str, returncode: int, stdout: str, stderr: str) -> dict:
    """Translate an inner loome hook's (exit code, stdout, stderr) to Antigravity JSON."""
    data = _parse_json(stdout)
    if event == "session_start":
        text = ""
        if data is not None:
            specific = data.get("hookSpecificOutput")
            if isinstance(specific, dict) and isinstance(specific.get("additionalContext"), str):
                text = specific["additionalContext"]
            elif isinstance(data.get("systemMessage"), str):
                text = data["systemMessage"]
        elif stdout.strip():
            text = stdout.strip()
        if not text:
            return {}
        return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}

    if event == "pre_tool_use":
        if returncode == 2:
            reason = stderr.strip() or stdout.strip() or "Blocked by loome hook."
            return {"decision": "deny", "reason": reason}
        if returncode == 0 and data is not None:
            specific = data.get("hookSpecificOutput")
            if isinstance(specific, dict):
                dec = specific.get("permissionDecision")
                reason = specific.get("permissionDecisionReason") or ""
                if dec == "deny":
                    out = {"decision": "deny"}
                    if isinstance(reason, str) and reason:
                        out["reason"] = reason
                    return out
                if dec == "ask":
                    out = {"decision": "ask"}
                    if isinstance(reason, str) and reason:
                        out["reason"] = reason
                    return out
            msg = data.get("systemMessage")
            if isinstance(msg, str) and msg:
                return {"decision": "allow", "reason": msg}
        return {"decision": "allow"}

    if event == "user_prompt_submit":
        if returncode == 2:
            reason = stderr.strip() or stdout.strip() or "Blocked by loome hook."
            return {
                "injectSteps": [{"errorMessage": {"userMessage": reason}}],
                "terminationBehavior": "terminate",
            }
        if returncode == 0 and data is not None:
            text = ""
            specific = data.get("hookSpecificOutput")
            if isinstance(specific, dict) and isinstance(specific.get("additionalContext"), str):
                text = specific["additionalContext"]
            elif isinstance(data.get("systemMessage"), str):
                text = data["systemMessage"]
            if text:
                return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
        return {}

    if event == "stop":
        if returncode == 2:
            reason = stderr.strip() or stdout.strip() or "Blocked by loome stop hook."
            return {"decision": "continue", "reason": reason}
        if returncode == 0 and data is not None and data.get("decision") == "block":
            out = {"decision": "continue"}
            reason = data.get("reason")
            if isinstance(reason, str) and reason:
                out["reason"] = reason
            return out
        return {"decision": "stop"}

    return {}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    event = argv[0] if argv else ""
    judge = event == "stop-judge"
    if judge:
        event = "stop"
    if len(argv) < 3 or argv[1] != "--":
        print(json.dumps(_FALLBACK.get(event, {})), flush=True)
        return 0
    command = " ".join(argv[2:])
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except ValueError:
        payload = {}

    inner_payload, cwd = to_loome_input(event, payload)
    if event == "user_prompt_submit" and not inner_payload.get("prompt"):
        print(json.dumps({}))
        return 0
    run_cwd = cwd if cwd and os.path.isdir(cwd) else None
    # Pass this install's root in LOOME_ROOT so repo-install inner commands do not
    # re-run `git rev-parse` inside a tool Cwd outside the install repo.
    env = dict(os.environ, LOOME_ROOT=str(Path(__file__).resolve().parents[2]), LOOME_HOST="antigravity")
    try:
        proc = subprocess.run(
            ["sh", "-c", command],
            input=json.dumps(inner_payload, ensure_ascii=False),
            text=True,
            capture_output=True,
            cwd=run_cwd,
            env=env,
        )
        result = to_antigravity_output(event, proc.returncode, proc.stdout, proc.stderr)
        # Never inject a command error as a system instruction. Capture and user
        # extensions keep their own exit-code contract.
        if judge and (proc.returncode != 0 or not result.get("reason", "").strip()
                      or inner_payload.get("stop_ineligible") or inner_payload.get("host_limit_hit")):
            result = _FALLBACK["stop"]
    except OSError:
        result = _FALLBACK.get(event, {})
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
