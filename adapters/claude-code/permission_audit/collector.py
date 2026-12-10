"""Claude Code permission-audit collector.

Reads:
  1. macOS Claude Desktop logs (~/Library/Logs/Claude/main*.log) joined to CLI
     transcripts via ~/Library/Application Support/Claude/claude-code-sessions/**/local_*.json.
  2. CLI transcripts (<CLAUDE_CONFIG_DIR or ~/.claude>/projects/*/*.jsonl and
     <session>/subagents/*.jsonl) for:
       - tool calls and results matching desktop emits;
       - CLI-only permission prompts (permissionDecision.source starting with
         "user", or unattended denials starting with "Claude requested permissions")
         not already recorded via desktop logs;
       - "continue" nudges (deduplicated by message uuid).

Never follows symlinks outside the expected roots; never modifies any file.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

HOST = "claude-code"

TS = r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)"
RE_EMIT = re.compile(TS + r".*Emitted tool permission request (\S+) for (\S+) in session (local_\S+)")
RE_RESP = re.compile(TS + r".*respondToToolPermission: requestId=([^,]+), decision=([a-zA-Z_]+)")
RE_MODE = re.compile(TS + r".*\[permissionMode\] spawn (local_\S+) mode=(\S+)(?:.*effective=(\S+))?")
UNATTENDED_DENIAL = "Claude requested permissions"


def _tool_kind(name: str) -> str:
    if name == "Bash":
        return "shell"
    if name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        return "write"
    if name == "Read":
        return "read"
    if name == "AskUserQuestion":
        return "question"
    if name == "ExitPlanMode":
        return "plan"
    if name == "Workflow":
        return "workflow"
    if name.startswith("computer:"):
        return "computer"
    if name.startswith("browser:"):
        return "browser"
    if name.startswith("mcp__"):
        return "mcp"
    return "other"


def _name_match(tu: str, logged: str) -> bool:
    if tu == logged:
        return True
    if ":" in logged:
        fam, act = logged.split(":", 1)
        if fam == "computer":
            return tu.startswith("mcp__computer-use__") and (act in tu or act == "request_access")
        if fam == "browser":
            return "claude-in-chrome" in tu or "Claude_Browser" in tu
    return tu.split("__")[-1] == logged.split("__")[-1]


def _extract_cmd(inp: dict) -> str:
    return (
        inp.get("command")
        or inp.get("file_path")
        or inp.get("url")
        or json.dumps({k: str(v)[:60] for k, v in inp.items()}, ensure_ascii=False)
    )


def _load_session(path: Path, root: Path, parse_iso, safe_within, with_sub: bool = False):
    files = [path]
    if with_sub:
        sub_dir = path.parent / path.stem / "subagents"
        if sub_dir.is_dir() and not sub_dir.is_symlink():
            files.extend(p for p in sorted(sub_dir.glob("*.jsonl")) if safe_within(p, root))
    ev = []
    for f in files:
        if not safe_within(f, root):
            continue
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        o = json.loads(line)
                    except Exception:
                        continue
                    t = o.get("timestamp")
                    if not t:
                        continue
                    try:
                        ts = parse_iso(t)
                    except ValueError:
                        continue
                    msg = o.get("message") or {}
                    c = msg.get("content")
                    typ = o.get("type")
                    if isinstance(c, str):
                        ev.append((ts, f"{typ}_text", c, o))
                        continue
                    for b in c or []:
                        if not isinstance(b, dict):
                            continue
                        bt = b.get("type")
                        if bt == "tool_use":
                            ev.append((ts, "tool_use", b, o))
                        elif bt == "tool_result":
                            rc = b.get("content")
                            if isinstance(rc, list):
                                rc = " ".join(x.get("text", "") for x in rc if isinstance(x, dict))
                            ev.append(
                                (
                                    ts,
                                    "tool_result",
                                    {"id": b.get("tool_use_id"), "text": str(rc)[:1200], "err": b.get("is_error")},
                                    o,
                                )
                            )
                        elif bt == "text":
                            ev.append((ts, f"{typ}_text", b.get("text", ""), o))
        except OSError:
            continue
    return ev


def _safe_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def collect(since: datetime, project_root: str, env: dict, helpers: dict) -> dict:
    home = Path(os.path.expanduser(env.get("HOME") or "~"))
    claude_dir = Path(os.path.expanduser(env.get("CLAUDE_CONFIG_DIR") or str(home / ".claude")))
    local_tz = helpers["LOCAL_TZ"]
    parse_iso = helpers["parse_iso"]
    safe_within = helpers["safe_within"]
    is_nudge_candidate = helpers["is_nudge_candidate"]
    classify_nudge = helpers["classify_nudge"]

    def parse_local(ts: str) -> datetime:
        return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=local_tz)

    logs_root = home / "Library/Logs/Claude"
    logs = (
        sorted(
            (p for p in logs_root.glob("main*.log") if safe_within(p, logs_root)),
            key=lambda p: (_safe_mtime(p), p.name),
        )
        if logs_root.is_dir() and not logs_root.is_symlink()
        else []
    )
    meta_root = home / "Library/Application Support/Claude/claude-code-sessions"
    meta_files = (
        sorted(p for p in meta_root.rglob("local_*.json") if safe_within(p, meta_root))
        if meta_root.is_dir() and not meta_root.is_symlink()
        else []
    )
    proj_dir = claude_dir / "projects"

    emits, resps, modes = {}, {}, {}
    for f in logs:
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if "permission" not in line.lower():
                        continue
                    m = RE_EMIT.search(line)
                    if m:
                        emits[m[2]] = {"ts": parse_local(m[1]), "tool": m[3], "local": m[4]}
                        continue
                    m = RE_RESP.search(line)
                    if m:
                        resps[m[2]] = {"ts": parse_local(m[1]), "decision": m[3]}
                        continue
                    m = RE_MODE.search(line)
                    if m:
                        modes[m[2]] = (m[3], m[4])
        except OSError:
            continue

    meta = {}
    for f in meta_files:
        try:
            with open(f, encoding="utf-8") as fh:
                d = json.load(fh)
        except Exception:
            continue
        ids = {d.get("cliSessionId"), d.get("lastAssistantCliSessionId")} - {None}
        sid = d.get("sessionId")
        if sid:
            meta[sid] = {
                "cli": ids,
                "archived": d.get("isArchived"),
                "mode": d.get("permissionMode"),
                "title": d.get("title"),
                "cwd": d.get("cwd"),
            }

    paths: dict[str, Path] = {}
    if proj_dir.is_dir() and not proj_dir.is_symlink():
        for p in sorted(proj_dir.glob("*/*.jsonl")):
            if safe_within(p, proj_dir):
                paths[p.stem] = p

    cache = {}
    records = []
    unmatched: Counter = Counter()
    matched_tool_ids: set[str] = set()

    def get_session(cli: str, with_sub: bool):
        key = (cli, with_sub)
        if key not in cache:
            p = paths.get(cli)
            cache[key] = _load_session(p, proj_dir, parse_iso, safe_within, with_sub=with_sub) if p else None
        return cache[key]

    # 1. Desktop log events joined to CLI transcripts
    for rid, e in sorted(emits.items(), key=lambda x: x[1]["ts"]):
        if e["ts"] < since:
            continue
        r = resps.get(rid)
        m = meta.get(e["local"])
        rec = {
            "host": HOST,
            "rid": rid,
            "ts": e["ts"].astimezone(local_tz).isoformat(),
            "day": e["ts"].astimezone(local_tz).strftime("%m-%d"),
            "tool": e["tool"],
            "tool_kind": _tool_kind(e["tool"]),
            "decision": r["decision"] if r else "none",
            "wait": (r["ts"] - e["ts"]).total_seconds() if r else None,
            "archived": m.get("archived") if m else None,
            "mode": (modes.get(e["local"]) or ((m or {}).get("mode"),))[0],
            "cmd": None,
            "desc": "",
            "result": "",
        }
        best = None
        if not m:
            unmatched["no_meta"] += 1
        else:
            for cli in m["cli"]:
                ev = get_session(cli, with_sub=True)
                if not ev:
                    continue
                for ts, kind, b, _o in ev:
                    if kind != "tool_use":
                        continue
                    tid = b.get("id")
                    if tid and tid in matched_tool_ids:
                        continue
                    # tool_use is recorded at or before the emit (up to 120s earlier in parallel batches,
                    # with 5s tolerance for log/transcript timestamp skew).
                    if (
                        _name_match(b.get("name", ""), e["tool"])
                        and timedelta(seconds=-5) <= e["ts"] - ts <= timedelta(seconds=120)
                    ):
                        dist = abs((e["ts"] - ts).total_seconds())
                        if best is None or dist < best[0]:
                            best = (dist, b, ev)
            if not best:
                unmatched["no_tool_use" if any(get_session(c, True) for c in m["cli"]) else "no_transcript"] += 1
        if best:
            b = best[1]
            if b.get("id"):
                matched_tool_ids.add(b["id"])
            inp = b.get("input") or {}
            rec["cmd"] = _extract_cmd(inp)
            rec["desc"] = inp.get("description", "")
            res = next((x[2] for x in best[2] if x[1] == "tool_result" and x[2]["id"] == b.get("id")), None)
            rec["result"] = res["text"] if res else ""
        records.append(rec)

    # 2. CLI-only permission prompts from transcripts not already captured via desktop logs
    cutoff_epoch = (since - timedelta(days=3)).timestamp()
    for cli, p in sorted(paths.items()):
        if _safe_mtime(p) < cutoff_epoch:
            continue
        ev = get_session(cli, with_sub=True)
        if not ev:
            continue
        tool_uses = {b.get("id"): (ts, b) for ts, kind, b, _o in ev if kind == "tool_use" and b.get("id")}
        for ts, kind, b, o in ev:
            if kind != "tool_result" or ts < since:
                continue
            tid = b.get("id")
            if not tid or tid in matched_tool_ids or tid not in tool_uses:
                continue
            pd = o.get("permissionDecision")
            source = str(pd.get("source") or "") if isinstance(pd, dict) else ""
            is_unattended = bool(b.get("err")) and str(b.get("text") or "").lstrip().startswith(UNATTENDED_DENIAL)
            if not source.startswith("user") and not is_unattended:
                continue
            tu_ts, tu = tool_uses[tid]
            tool_name = tu.get("name") or "?"
            decision = (
                "unattended-deny"
                if is_unattended
                else (
                    "asked"
                    if tool_name == "AskUserQuestion"
                    else (
                        "always"
                        if "always" in str(pd.get("decision") or "").lower()
                        else "once"
                        if str(pd.get("decision") or "").lower().startswith(("accept", "allow"))
                        else "deny"
                    )
                )
            )
            inp = tu.get("input") or {}
            matched_tool_ids.add(tid)
            records.append(
                {
                    "host": HOST,
                    "rid": f"cli:{tid}",
                    "ts": tu_ts.astimezone(local_tz).isoformat(),
                    "day": tu_ts.astimezone(local_tz).strftime("%m-%d"),
                    "tool": tool_name,
                    "tool_kind": _tool_kind(tool_name),
                    "decision": decision,
                    "wait": None,
                    "archived": None,
                    "mode": None,
                    "cmd": _extract_cmd(inp),
                    "desc": inp.get("description", ""),
                    "result": str(b.get("text") or ""),
                }
            )

    # 3. Structural short-reply nudge candidates (top-level sessions, deduplicated by message uuid)
    nudges = []
    seen_uuid: set[str] = set()
    for cli, p in sorted(paths.items()):
        if _safe_mtime(p) < cutoff_epoch:
            continue
        ev = get_session(cli, with_sub=False)
        if not ev:
            continue
        after_agent_turn = False
        last_asst, last_tool_kind, last_wrap = "", None, None
        last_tool_error = False
        pending_background = False
        for ts, kind, b, o in ev:
            if kind == "assistant_text":
                if str(b).strip():
                    last_asst = str(b)
                    after_agent_turn = True
                    last_tool_kind = None
                    last_wrap = None
            elif kind == "tool_use":
                after_agent_turn = True
                last_tool_error = False
                name = b.get("name") or ""
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                last_tool_kind = _tool_kind(name)
                last_wrap = inp if name.endswith("wrap_up") else None
                if inp.get("run_in_background") is True:
                    pending_background = True
            elif kind == "tool_result":
                last_tool_error = bool(b.get("err"))
            elif kind == "user_text":
                raw_u = str(b)
                if raw_u.lstrip().startswith("<task-notification>"):
                    pending_background = False
                    continue
                if raw_u.lstrip().startswith("[Request interrupted by user"):
                    after_agent_turn = False
                    last_asst, last_tool_kind, last_wrap = "", None, None
                    last_tool_error = False
                    pending_background = False
                    continue
                if o.get("isMeta") or raw_u.startswith("<"):
                    continue
                txt = raw_u.strip()
                uid = o.get("uuid")
                if ts < since or (uid and uid in seen_uuid):
                    after_agent_turn = False
                    last_asst, last_tool_kind, last_wrap = "", None, None
                    last_tool_error = False
                    pending_background = False
                    continue
                if uid:
                    seen_uuid.add(uid)
                if is_nudge_candidate(txt, after_agent_turn=after_agent_turn):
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
                            "session": cli,
                            "text": txt[:40],
                            "why": why,
                            "ask": str((last_wrap or {}).get("ask") or "") if why.startswith("wrap") else "",
                            "tail": last_asst[-1200:],
                        }
                    )
                after_agent_turn = False
                last_asst, last_tool_kind, last_wrap = "", None, None
                last_tool_error = False
                pending_background = False

    coverage = (
        "desktop-logs+transcripts"
        if logs
        else ("transcripts-only" if paths else "none")
    )
    notes = []
    if logs:
        notes.append("UI prompt reasons (e.g. expansion obfuscation) are not in logs; pasted UI reasons take precedence.")
    elif paths:
        notes.append("No desktop logs found; collected CLI transcript permission decisions without wait times.")
    return {
        "records": records,
        "nudges": nudges,
        "meta": {
            "available": bool(logs or paths),
            "n_emit": len(emits),
            "n_resp": len(resps),
            "n_sessions": len(meta) or len(paths),
            "archived_sessions": sum(1 for m in meta.values() if m.get("archived")),
            "unmatched": dict(unmatched),
            "coverage": coverage,
            "notes": notes,
        },
    }
