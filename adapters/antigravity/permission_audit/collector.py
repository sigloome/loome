"""Antigravity (Desktop App and agy CLI) permission-audit collector.

Reads compact conversation transcripts under:
  - <ANTIGRAVITY_HOME or ~/.gemini/antigravity>/brain/<id>/.system_generated/logs/transcript.jsonl
  - <ANTIGRAVITY_CLI_HOME or ~/.gemini/antigravity-cli>/brain/<id>/.system_generated/logs/transcript.jsonl

Extracts:
  - run_command calls with BypassSandbox=true (explicit out-of-sandbox permission prompts);
  - sandboxed run_command calls that returned sandbox errors ("There were sandbox errors...");
  - structured question prompts (ask_question);
  - "continue" nudges from USER_EXPLICIT / USER_INPUT turns.

Tool calls within one PLANNER_RESPONSE are paired FIFO with subsequent MODEL/GENERIC
steps in the same turn. transcript.jsonl does not log interactive approval clicks
(once/always/deny) or wait times. Never follows symlinks outside brain/; never
modifies any file.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path

HOST = "antigravity"

SANDBOX_ERR = re.compile(r"There were sandbox errors that may or may not be related to the failure", re.I)
NONZERO_EXIT_RE = re.compile(r"(?:^|\n)\s*(?:Command exited with code|Process exited with code|exit code[: ]+)\s*([1-9]\d*)", re.I)
TOOL_ERR_RE = re.compile(r"Encountered error in tool execution", re.I)
USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
META_RE = re.compile(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", re.S)
SETTINGS_RE = re.compile(r"<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>", re.S)


def _unquote(val):
    """transcript.jsonl stores tool arg values as JSON-encoded strings (e.g. '"ls -la"' or 'true')."""
    if not isinstance(val, str):
        return val
    s = val.strip()
    if (s.startswith('"') and s.endswith('"')) or s in ("true", "false", "null") or s.startswith(("{", "[")):
        try:
            return json.loads(s)
        except ValueError:
            pass
    return val


def _as_str(val) -> str:
    u = _unquote(val)
    return "" if u is None else str(u)


def _is_truthy(val) -> bool:
    v = _unquote(val)
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() == "true"
    return bool(v)


def _extract_user_text(content: str) -> str:
    m = USER_REQ_RE.search(content)
    if m:
        return m.group(1).strip()
    text = META_RE.sub("", content)
    text = SETTINGS_RE.sub("", text)
    return text.strip()


def _tool_kind(name: str) -> str:
    if name == "run_command":
        return "shell"
    if name in ("write_file", "edit_file"):
        return "write"
    if name == "read_file":
        return "read"
    if name == "ask_question":
        return "question"
    if name == "ExitPlanMode":
        return "plan"
    if name.startswith("mcp__") or "/" in name:
        return "mcp"
    return "other"


def collect(since: datetime, project_root: str, env: dict, helpers: dict) -> dict:
    home = os.path.expanduser(env.get("HOME") or "~")
    roots = [
        ("app", Path(env.get("ANTIGRAVITY_HOME") or os.path.join(home, ".gemini", "antigravity")).expanduser()),
        ("cli", Path(env.get("ANTIGRAVITY_CLI_HOME") or os.path.join(home, ".gemini", "antigravity-cli")).expanduser()),
    ]
    local_tz = helpers["LOCAL_TZ"]
    parse_iso = helpers["parse_iso"]
    safe_within = helpers["safe_within"]
    is_nudge_candidate = helpers["is_nudge_candidate"]
    classify_nudge = helpers["classify_nudge"]

    transcripts: list[tuple[str, str, Path]] = []
    seen_real: set[Path] = set()
    for surface, root in roots:
        brain = root / "brain"
        if not brain.is_dir() or brain.is_symlink():
            continue
        for p in sorted(brain.glob("*/.system_generated/logs/transcript.jsonl")):
            if not safe_within(p, brain):
                continue
            rp = p.resolve()
            if rp in seen_real:
                continue
            seen_real.add(rp)
            conv_id = p.parents[2].name
            transcripts.append((surface, conv_id, p))

    cutoff_epoch = (since - timedelta(days=3)).timestamp()
    records: list[dict] = []
    nudges: list[dict] = []
    seen_nudges: set[tuple[str, str, object]] = set()
    n_sessions = 0

    for surface, conv_id, path in transcripts:
        try:
            if path.stat().st_mtime < cutoff_epoch:
                continue
        except OSError:
            continue

        n_sessions += 1
        after_agent_turn = False
        last_asst = ""
        last_tool_kind = None
        last_wrap = None
        last_tool_error = False
        pending_background = False
        pending_calls: list[dict] = []

        try:
            fh = open(path, encoding="utf-8", errors="replace")
        except OSError:
            continue

        with fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    step = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(step, dict):
                    continue

                ts_raw = step.get("created_at")
                if not isinstance(ts_raw, str):
                    continue
                try:
                    ts = parse_iso(ts_raw)
                except ValueError:
                    continue

                stype = step.get("type")
                source = step.get("source")
                step_idx = step.get("step_index")

                if stype == "PLANNER_RESPONSE":
                    pending_calls = []
                    content = step.get("content")
                    tcs = step.get("tool_calls") or []
                    if isinstance(content, str) and content.strip():
                        last_asst = content
                        after_agent_turn = True
                        last_tool_kind = None
                        last_wrap = None
                    for ci, tc in enumerate(tcs):
                        if not isinstance(tc, dict):
                            continue
                        after_agent_turn = True
                        last_tool_error = False
                        name = str(tc.get("name") or "")
                        args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                        tk = _tool_kind(name)
                        last_tool_kind = tk
                        ask_val = _as_str(args.get("ask")).strip() if name.endswith("wrap_up") else ""
                        last_wrap = {"ask": ask_val} if ask_val else None
                        if name in ("invoke_subagent", "run_workflow"):
                            pending_background = True
                        bypass = _is_truthy(args.get("BypassSandbox")) if name == "run_command" else False
                        cmd = _as_str(args.get("CommandLine") or args.get("Path"))
                        desc = _as_str(args.get("toolSummary"))
                        emitted = None
                        if ts >= since:
                            if name == "run_command" and bypass:
                                emitted = {
                                    "host": HOST,
                                    "rid": f"agy:{surface}:{conv_id}:{step_idx}:{ci}",
                                    "ts": ts.astimezone(local_tz).isoformat(),
                                    "day": ts.astimezone(local_tz).strftime("%m-%d"),
                                    "tool": name,
                                    "tool_kind": "shell",
                                    "decision": "escalated",
                                    "wait": None,
                                    "archived": None,
                                    "mode": surface,
                                    "cmd": cmd,
                                    "desc": desc,
                                    "result": "",
                                    "mech_hint": "sandbox-bypass",
                                }
                                records.append(emitted)
                            elif name == "ask_question":
                                qs = _unquote(args.get("questions"))
                                qtxt = ""
                                if isinstance(qs, list):
                                    qtxt = "; ".join(
                                        str(q.get("question") or "") for q in qs if isinstance(q, dict)
                                    )
                                emitted = {
                                    "host": HOST,
                                    "rid": f"agy:{surface}:{conv_id}:{step_idx}:{ci}",
                                    "ts": ts.astimezone(local_tz).isoformat(),
                                    "day": ts.astimezone(local_tz).strftime("%m-%d"),
                                    "tool": name,
                                    "tool_kind": "question",
                                    "decision": "asked",
                                    "wait": None,
                                    "archived": None,
                                    "mode": surface,
                                    "cmd": qtxt,
                                    "desc": "",
                                    "result": "",
                                }
                                records.append(emitted)
                        pending_calls.append(
                            {
                                "ts": ts,
                                "step_idx": step_idx,
                                "ci": ci,
                                "name": name,
                                "bypass": bypass,
                                "cmd": cmd,
                                "desc": desc,
                                "emitted": emitted,
                            }
                        )
                elif stype == "GENERIC" and source == "MODEL" and pending_calls:
                    call = pending_calls.pop(0)
                    out_txt = str(step.get("content") or "")
                    last_tool_error = bool(
                        (call["name"] == "run_command" and NONZERO_EXIT_RE.search(out_txt))
                        or TOOL_ERR_RE.search(out_txt)
                    )
                    if call["emitted"] is not None:
                        call["emitted"]["result"] = out_txt[:1200]
                    elif (
                        call["name"] == "run_command"
                        and not call["bypass"]
                        and call["ts"] >= since
                        and SANDBOX_ERR.search(out_txt)
                    ):
                        records.append(
                            {
                                "host": HOST,
                                "rid": f"agy:{surface}:{conv_id}:{call['step_idx']}:{call['ci']}:sbx",
                                "ts": call["ts"].astimezone(local_tz).isoformat(),
                                "day": call["ts"].astimezone(local_tz).strftime("%m-%d"),
                                "tool": call["name"],
                                "tool_kind": "shell",
                                "decision": "blocked",
                                "wait": None,
                                "archived": None,
                                "mode": surface,
                                "cmd": call["cmd"],
                                "desc": call["desc"],
                                "result": out_txt[:1200],
                                "mech_hint": "sandbox-error",
                            }
                        )
                elif stype == "USER_INPUT" and source != "USER_EXPLICIT":
                    # Non-explicit USER_INPUT carries system wakeups (for example completed background tasks).
                    pending_background = False
                elif source == "USER_EXPLICIT" and stype == "USER_INPUT":
                    pending_calls = []
                    txt = _extract_user_text(str(step.get("content") or ""))
                    nkey = (surface, conv_id, step_idx)
                    if ts >= since and nkey not in seen_nudges and is_nudge_candidate(
                        txt, after_agent_turn=after_agent_turn
                    ):
                        seen_nudges.add(nkey)
                        why = classify_nudge(
                            last_tool_kind,
                            last_wrap,
                            last_tool_error=last_tool_error,
                            pending_background=pending_background,
                        )
                        nudges.append(
                            {
                                "host": HOST,
                                "ts": ts.astimezone(local_tz).isoformat(),
                                "day": ts.astimezone(local_tz).strftime("%m-%d"),
                                "session": f"{surface}:{conv_id}",
                                "text": txt[:40],
                                "why": why,
                                "ask": _as_str((last_wrap or {}).get("ask")) if why.startswith("wrap") else "",
                                "tail": last_asst[-1200:],
                            }
                        )
                    after_agent_turn = False
                    last_asst = ""
                    last_tool_kind = None
                    last_wrap = None
                    last_tool_error = False
                    pending_background = False

    notes = []
    if n_sessions:
        notes.append(
            "Antigravity transcript.jsonl records BypassSandbox escalations, sandbox blocks, "
            "ask_question prompts, and nudges; UI allow/deny clicks and wait times are not logged."
        )
    return {
        "records": records,
        "nudges": nudges,
        "meta": {
            "available": bool(n_sessions),
            "n_emit": len(records),
            "n_resp": 0,
            "n_sessions": n_sessions,
            "archived_sessions": 0,
            "unmatched": {},
            "coverage": "transcripts-only" if n_sessions else "none",
            "notes": notes,
        },
    }
