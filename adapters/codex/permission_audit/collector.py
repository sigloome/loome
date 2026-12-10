"""Codex permission-audit collector.

Reads Codex rollouts under <CODEX_HOME or ~/.codex>/sessions/**/rollout-*.jsonl
and archived_sessions/**/rollout-*.jsonl.

Extracts:
  - event_msg approval requests (*_approval_request);
  - explicit sandbox escalation requests (sandbox_permissions == "require_escalated");
  - sandbox write/permission blocks reported in non-zero tool outputs;
  - structured question calls (request_user_input*);
  - "continue" nudges from human user messages (excluding injected context).

Note: Codex rollouts do not store user approval wait times or button clicks,
and may not persist every approval dialog. Never follows symlinks outside
CODEX_HOME; never modifies any file.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path

HOST = "codex"

APPROVAL_SUFFIX = "_approval_request"
QUESTION_TOOL_PREFIX = "request_user_input"
SHELL_TOOLS = {"shell", "shell_command", "exec_command", "local_shell", "Bash"}
WRITE_TOOLS = {"apply_patch", "write_file", "edit_file", "Write", "Edit"}
SANDBOX_ERR = re.compile(
    r"(readonly database|Read-only file system|Operation not permitted|sandbox.*denied|permission denied)",
    re.I,
)
EXIT_ZERO_RE = re.compile(r"(?i)(?:process exited with code|exit code[:\s]+)\s*0\b")
NONZERO_EXIT_RE = re.compile(r"(?:^|\n)\s*(?:Process exited with code|exit code[: ]+)\s*([1-9]\d*)", re.I)
INJECTED_PREFIXES = (
    "# AGENTS.md instructions",
    "<environment_context",
    "<user_instructions",
    "Side conversation boundary",
    "<send_user_message_question_reply>",
    "# Files mentioned by the user",
    "# Selected text",
    "# Response annotations",
    "# Browser comments",
)


def _text(content) -> str:
    if isinstance(content, list):
        return "".join(x.get("text", "") for x in content if isinstance(x, dict))
    return content if isinstance(content, str) else ""


def _tool_kind(name: str) -> str:
    if name in SHELL_TOOLS:
        return "shell"
    if name in WRITE_TOOLS:
        return "write"
    if name.startswith(QUESTION_TOOL_PREFIX):
        return "question"
    if name == "ExitPlanMode":
        return "plan"
    if name.startswith("mcp__") or "/" in name:
        return "mcp"
    return "other"


def _format_cmd(val) -> str:
    if isinstance(val, list):
        return " ".join(str(x) for x in val)
    return str(val or "")


def _format_patch_target(payload: dict) -> str:
    if payload.get("file_path"):
        return str(payload["file_path"])
    if payload.get("path"):
        return str(payload["path"])
    changes = payload.get("changes")
    if isinstance(changes, dict):
        return ", ".join(str(k) for k in changes.keys())
    return str(changes or "")


def _parse_args(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            d = json.loads(raw)
            if isinstance(d, dict):
                return d
        except ValueError:
            pass
    return {}


def collect(since: datetime, project_root: str, env: dict, helpers: dict) -> dict:
    home = os.path.expanduser(env.get("HOME") or "~")
    codex_home = Path(env.get("CODEX_HOME") or os.path.join(home, ".codex")).expanduser()
    local_tz = helpers["LOCAL_TZ"]
    parse_iso = helpers["parse_iso"]
    safe_within = helpers["safe_within"]
    is_nudge_candidate = helpers["is_nudge_candidate"]
    classify_nudge = helpers["classify_nudge"]

    rollouts: list[tuple[Path, bool]] = []
    for sub, archived in (("sessions", False), ("archived_sessions", True)):
        root = codex_home / sub
        if root.is_dir() and not root.is_symlink():
            for p in sorted(root.rglob("rollout-*.jsonl")):
                if safe_within(p, root):
                    rollouts.append((p, archived))

    cutoff_epoch = (since - timedelta(days=3)).timestamp()
    records: list[dict] = []
    nudges: list[dict] = []
    seen_nudges: set[tuple[str, str, str]] = set()
    n_sessions = 0
    archived_sessions = 0

    for path, is_archived in rollouts:
        try:
            if path.stat().st_mtime < cutoff_epoch:
                continue
        except OSError:
            continue

        n_sessions += 1
        if is_archived:
            archived_sessions += 1

        session_id = path.stem
        policy = None
        calls: dict[str, dict] = {}
        emitted_by_call: dict[str, dict] = {}
        after_agent_turn = False
        last_asst = ""
        last_tool_kind = None
        last_wrap = None
        last_tool_error = False
        last_ts = None

        try:
            fh = open(path, encoding="utf-8", errors="replace")
        except OSError:
            continue

        with fh:
            for idx, line in enumerate(fh):
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                ts_raw = rec.get("timestamp")
                if isinstance(ts_raw, str):
                    try:
                        last_ts = parse_iso(ts_raw)
                    except ValueError:
                        pass
                ts = last_ts
                t, p = rec.get("type"), rec.get("payload")
                if not isinstance(p, dict):
                    continue

                if t == "session_meta":
                    session_id = str(p.get("id") or p.get("session_id") or session_id)
                elif t == "turn_context":
                    if isinstance(p.get("approval_policy"), str):
                        policy = p["approval_policy"]
                elif t == "event_msg":
                    et = str(p.get("type") or "")
                    if et == "turn_aborted" and p.get("reason") == "interrupted":
                        after_agent_turn = False
                        last_asst = ""
                        last_tool_kind = None
                        last_wrap = None
                        last_tool_error = False
                    elif et.endswith(APPROVAL_SUFFIX) and ts and ts >= since:
                        kind_prefix = et[: -len(APPROVAL_SUFFIX)] or "other"
                        call_id = str(p.get("call_id") or f"{session_id}:{idx}")
                        if kind_prefix == "exec":
                            tk, tool = "shell", "exec"
                            cmd = _format_cmd(p.get("command") or p.get("cmd"))
                        elif kind_prefix == "apply_patch":
                            tk, tool = "write", "apply_patch"
                            cmd = _format_patch_target(p)
                        elif "mcp" in kind_prefix:
                            tk = "mcp"
                            tool = str(p.get("tool_name") or p.get("server") or kind_prefix)
                            cmd = json.dumps(p.get("arguments") or {}, ensure_ascii=False)
                        else:
                            tk, tool = "other", kind_prefix
                            cmd = _format_cmd(p.get("command") or p.get("reason") or "")

                        if call_id in emitted_by_call:
                            emitted_by_call[call_id]["decision"] = "asked"
                            if cmd and not emitted_by_call[call_id].get("cmd"):
                                emitted_by_call[call_id]["cmd"] = cmd
                            continue

                        item = {
                            "host": HOST,
                            "rid": f"codex:{call_id}",
                            "ts": ts.astimezone(local_tz).isoformat(),
                            "day": ts.astimezone(local_tz).strftime("%m-%d"),
                            "tool": tool,
                            "tool_kind": tk,
                            "decision": "asked",
                            "wait": None,
                            "archived": is_archived,
                            "mode": policy,
                            "cmd": cmd,
                            "desc": str(p.get("reason") or p.get("justification") or ""),
                            "result": "",
                            "mech_hint": "approval-request",
                        }
                        emitted_by_call[call_id] = item
                        records.append(item)
                elif t == "response_item":
                    pt = p.get("type")
                    if pt in ("function_call", "custom_tool_call"):
                        after_agent_turn = True
                        last_tool_error = False
                        name = str(p.get("name") or "")
                        call_id = str(p.get("call_id") or p.get("id") or f"{session_id}:{idx}")
                        args = _parse_args(p.get("arguments") or p.get("input"))
                        tk = _tool_kind(name)
                        last_tool_kind = tk
                        last_wrap = args if name.endswith("wrap_up") else None
                        cmd = _format_cmd(args.get("cmd") or args.get("command") or args.get("file_path") or "")
                        calls[call_id] = {"ts": ts, "name": name, "tk": tk, "args": args, "cmd": cmd}

                        if ts and ts >= since:
                            if name.startswith(QUESTION_TOOL_PREFIX):
                                qs = args.get("questions") or []
                                qtxt = "; ".join(
                                    str(q.get("question") or q.get("header") or "")
                                    for q in qs
                                    if isinstance(q, dict)
                                )
                                if call_id in emitted_by_call:
                                    if qtxt and not emitted_by_call[call_id].get("cmd"):
                                        emitted_by_call[call_id]["cmd"] = qtxt
                                else:
                                    item = {
                                        "host": HOST,
                                        "rid": f"codex:{call_id}",
                                        "ts": ts.astimezone(local_tz).isoformat(),
                                        "day": ts.astimezone(local_tz).strftime("%m-%d"),
                                        "tool": name,
                                        "tool_kind": "question",
                                        "decision": "asked",
                                        "wait": None,
                                        "archived": is_archived,
                                        "mode": policy,
                                        "cmd": qtxt,
                                        "desc": "",
                                        "result": "",
                                    }
                                    emitted_by_call[call_id] = item
                                    records.append(item)
                            elif args.get("sandbox_permissions") == "require_escalated":
                                if call_id in emitted_by_call:
                                    if cmd and not emitted_by_call[call_id].get("cmd"):
                                        emitted_by_call[call_id]["cmd"] = cmd
                                    if args.get("justification") and not emitted_by_call[call_id].get("desc"):
                                        emitted_by_call[call_id]["desc"] = str(args["justification"])
                                else:
                                    item = {
                                        "host": HOST,
                                        "rid": f"codex:{call_id}",
                                        "ts": ts.astimezone(local_tz).isoformat(),
                                        "day": ts.astimezone(local_tz).strftime("%m-%d"),
                                        "tool": name,
                                        "tool_kind": "shell",
                                        "decision": "escalated",
                                        "wait": None,
                                        "archived": is_archived,
                                        "mode": policy,
                                        "cmd": cmd,
                                        "desc": str(args.get("justification") or ""),
                                        "result": "",
                                        "mech_hint": "sandbox-escalation",
                                    }
                                    emitted_by_call[call_id] = item
                                    records.append(item)
                    elif pt in ("function_call_output", "custom_tool_call_output"):
                        call_id = str(p.get("call_id") or "")
                        out_txt = str(p.get("output") or "")
                        info_for_err = calls.get(call_id)
                        last_tool_error = bool(
                            p.get("is_error") is True
                            or (info_for_err and info_for_err["tk"] == "shell" and NONZERO_EXIT_RE.search(out_txt))
                        )
                        if call_id in emitted_by_call:
                            emitted_by_call[call_id]["result"] = out_txt[:1200]
                        elif call_id in calls and SANDBOX_ERR.search(out_txt) and not EXIT_ZERO_RE.search(out_txt):
                            info = calls[call_id]
                            cts = info.get("ts") or ts
                            if info["tk"] == "shell" and cts and cts >= since:
                                item = {
                                    "host": HOST,
                                    "rid": f"codex:err:{call_id}",
                                    "ts": cts.astimezone(local_tz).isoformat(),
                                    "day": cts.astimezone(local_tz).strftime("%m-%d"),
                                    "tool": info["name"],
                                    "tool_kind": "shell",
                                    "decision": "blocked",
                                    "wait": None,
                                    "archived": is_archived,
                                    "mode": policy,
                                    "cmd": info["cmd"],
                                    "desc": "",
                                    "result": out_txt[:1200],
                                    "mech_hint": "sandbox-error",
                                }
                                emitted_by_call[call_id] = item
                                records.append(item)
                    elif pt == "message" and p.get("role") == "assistant":
                        txt = _text(p.get("content"))
                        if txt.strip():
                            last_asst = txt
                            after_agent_turn = True
                            last_tool_kind = None
                            last_wrap = None
                    elif pt == "message" and p.get("role") == "user":
                        txt = _text(p.get("content")).strip()
                        if not txt or txt.startswith(INJECTED_PREFIXES):
                            continue
                        if ts and ts >= since and is_nudge_candidate(txt, after_agent_turn=after_agent_turn):
                            ts_iso = ts.astimezone(local_tz).isoformat()
                            nkey = (session_id, ts_iso, txt[:40])
                            if nkey not in seen_nudges:
                                seen_nudges.add(nkey)
                                why = classify_nudge(
                                    last_tool_kind,
                                    last_wrap,
                                    last_tool_error=last_tool_error,
                                    pending_background=False,
                                )
                                nudges.append(
                                    {
                                        "host": HOST,
                                        "ts": ts_iso,
                                        "day": ts.astimezone(local_tz).strftime("%m-%d"),
                                        "session": session_id,
                                        "text": txt[:40],
                                        "why": why,
                                        "ask": str((last_wrap or {}).get("ask") or "") if why.startswith("wrap") else "",
                                        "tail": last_asst[-1200:],
                                    }
                                )
                        after_agent_turn = False
                        last_asst = ""
                        last_tool_kind = None
                        last_wrap = None
                        last_tool_error = False

    notes = []
    if n_sessions:
        notes.append(
            "Codex rollouts do not record approval wait times or button decisions, "
            "and may not persist every approval dialog."
        )
    return {
        "records": records,
        "nudges": nudges,
        "meta": {
            "available": bool(n_sessions),
            "n_emit": len(records),
            "n_resp": 0,
            "n_sessions": n_sessions,
            "archived_sessions": archived_sessions,
            "unmatched": {},
            "coverage": "transcripts-only" if n_sessions else "none",
            "notes": notes,
        },
    }
