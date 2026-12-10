"""Codex side of the transcripts port (see core/bench/README.md).

Rollouts live at <home>/sessions/YYYY/MM/DD/rollout-<time>-<session>.jsonl
(or under archived_sessions/), where <home> is $CODEX_HOME or ~/.codex.

Counting rules (only counts and identifiers leave this module, never content):
  question_rounds     one request_user_input(_async) call = 1.
  text_questions      heuristic: the last assistant text before a human
                      message ends with a question mark in its tail.
  permission_prompts  event_msg types ending in "_approval_request" (exec,
                      apply_patch). No local rollout has one yet, so the
                      format is unverified, and rollouts may not keep them:
                      with no such event the count is None (unmeasured)
                      unless every approval_policy is "never".
  user_interrupts     event_msg turn_aborted with reason "interrupted".
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

QUESTION_TOOL_PREFIX = "request_user_input"
APPROVAL_SUFFIX = "_approval_request"
QUESTION_TAIL = 400
QUESTION_MARKS = ("?", "？")
SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
# Host-injected user items: never typed by the human.
INJECTED_PREFIXES = ("# AGENTS.md instructions", "<environment_context", "<user_instructions",
                     "Side conversation boundary")
# Answer to request_user_input: already counted as a question round.
QUESTION_REPLY_PREFIX = "<send_user_message_question_reply>"
# Desktop attachments that accompany a human turn.
ATTACHMENT_PREFIXES = ("# Files mentioned by the user", "# Selected text",
                       "# Response annotations", "# Browser comments")


def codex_home(env) -> Path:
    value = env.get("CODEX_HOME")
    return Path(value).expanduser() if value else Path(os.path.expanduser("~")) / ".codex"


def read_jsonl(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict):
                yield rec


def locate(session_id: str, env) -> list[Path]:
    if not SESSION_ID.match(session_id):
        return []
    home = codex_home(env)
    hits = []
    for sub in ("sessions", "archived_sessions"):
        root = home / sub
        if root.is_dir():
            hits += root.rglob(f"rollout-*-{session_id}.jsonl")
    return sorted(hits)


def detect(path: Path) -> bool:
    for i, rec in enumerate(read_jsonl(path)):
        if rec.get("type") == "session_meta":
            return True
        if "sessionId" in rec or i >= 20:
            return False
    return False


def companions(path: Path) -> list[tuple[Path, str]]:
    return []


def _text(content) -> str:
    if isinstance(content, list):
        return "".join(x.get("text", "") for x in content if isinstance(x, dict))
    return content if isinstance(content, str) else ""


def describe(path: Path) -> dict:
    meta = {"session_id": None, "cli_version": None, "entrypoint": None, "cwd": None,
            "git_branch": None, "models": [], "started_at": None, "ended_at": None}
    models = set()
    for rec in read_jsonl(path):
        t, p = rec.get("type"), rec.get("payload") or {}
        ts = rec.get("timestamp")
        if isinstance(ts, str):
            meta["started_at"] = meta["started_at"] or ts
            meta["ended_at"] = ts
        if t == "session_meta" and isinstance(p, dict):
            meta["session_id"] = meta["session_id"] or p.get("id") or p.get("session_id")
            meta["cli_version"] = meta["cli_version"] or p.get("cli_version")
            meta["entrypoint"] = meta["entrypoint"] or p.get("originator")
            meta["cwd"] = meta["cwd"] or p.get("cwd")
            git = p.get("git")
            if isinstance(git, dict):
                meta["git_branch"] = meta["git_branch"] or git.get("branch")
        elif t == "turn_context" and isinstance(p, dict) and isinstance(p.get("model"), str):
            models.add(p["model"])
    meta["models"] = sorted(models)
    return meta


def count(path: Path) -> dict:
    m = {"question_rounds": 0, "questions_total": 0, "text_questions": 0,
         "permission_approved": 0, "permission_denied": 0, "permission_unattended": 0,
         "permission_by_tool": {}, "user_interrupts": 0, "human_messages": 0,
         "tool_calls": 0, "subagent_files": 0, "tokens": None, "cost_usd": None,
         "permission_requests": 0, "approval_policy": []}
    policies = set()
    last_total = None
    last_text, pending = "", False
    turn_plain = turn_attach = 0

    def close_turn():
        # A turn whose only human input is an attachment still counts as one message.
        if turn_attach and not turn_plain:
            m["human_messages"] += 1

    for rec in read_jsonl(path):
        t, p = rec.get("type"), rec.get("payload")
        if not isinstance(p, dict):
            continue
        if t == "turn_context" and isinstance(p.get("approval_policy"), str):
            policies.add(p["approval_policy"])
        elif t == "event_msg":
            et = str(p.get("type") or "")
            info = p.get("info")
            if et == "token_count" and isinstance(info, dict) and isinstance(info.get("total_token_usage"), dict):
                last_total = info["total_token_usage"]  # cumulative; keep the last one
            elif et == "task_started":
                close_turn()
                turn_plain = turn_attach = 0
            elif et == "turn_aborted" and p.get("reason") == "interrupted":
                m["user_interrupts"] += 1
                pending = False
            elif et.endswith(APPROVAL_SUFFIX):
                m["permission_requests"] += 1
                kind = et[: -len(APPROVAL_SUFFIX)] or "?"
                m["permission_by_tool"][kind] = m["permission_by_tool"].get(kind, 0) + 1
        elif t == "response_item":
            pt = p.get("type")
            if pt in ("function_call", "custom_tool_call"):
                m["tool_calls"] += 1
                pending = False
                if str(p.get("name") or "").startswith(QUESTION_TOOL_PREFIX):
                    m["question_rounds"] += 1
                    try:
                        args = json.loads(p.get("arguments") or "{}")
                        m["questions_total"] += len(args.get("questions") or [])
                    except (json.JSONDecodeError, AttributeError, TypeError):
                        pass
            elif pt == "message" and p.get("role") == "assistant":
                text = _text(p.get("content"))
                if text.strip():
                    last_text, pending = text, True
            elif pt == "message" and p.get("role") == "user":
                text = _text(p.get("content")).lstrip()
                if not text or text.startswith(INJECTED_PREFIXES):
                    continue
                if text.startswith(QUESTION_REPLY_PREFIX):
                    pending = False
                    continue
                if text.startswith(ATTACHMENT_PREFIXES):
                    turn_attach += 1
                    continue
                tail = last_text.rstrip()[-QUESTION_TAIL:]
                if m["human_messages"] and pending and any(q in tail for q in QUESTION_MARKS):
                    m["text_questions"] += 1
                m["human_messages"] += 1
                turn_plain += 1
                pending = False
    close_turn()
    if last_total:
        m["tokens"] = {
            "input": last_total.get("input_tokens", 0),
            "output": last_total.get("output_tokens", 0),
            "cache_read": last_total.get("cached_input_tokens", 0),
            "cache_write": last_total.get("cache_write_input_tokens", 0),
            "reasoning": last_total.get("reasoning_output_tokens", 0),
            "input_includes_cache": True,  # OpenAI convention: cached tokens are part of input
        }
    m["approval_policy"] = sorted(policies)
    # An approval request is shown to the user whatever they answer; the
    # answer is not in the rollout, so it is not split into approved/denied.
    # Rollouts may not persist approval requests at all, so zero is only
    # trusted when the policy never asks; otherwise it is unmeasured (None).
    if m["permission_requests"] or (policies and policies <= {"never"}):
        m["permission_prompts"] = m["permission_requests"]
    else:
        m["permission_prompts"] = None
    return m


# --- automatic feedback chain: signal event emission (design §5.1, §12 step 3) ---

_SHORT_REPLY_MAX_LEN = 20
_NONZERO_EXIT_RE = re.compile(r"(?:^|\n)\s*(?:Process exited with code|exit code[: ]+)\s*([1-9]\d*)", re.I)


def _is_short_reply(text: str) -> bool:
    s = text.strip()
    return bool(s) and len(s) <= _SHORT_REPLY_MAX_LEN and not s.startswith(("/", "<"))


def _parse_tool_args(raw) -> dict:
    try:
        args = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except (ValueError, TypeError):
        return {}
    return args if isinstance(args, dict) else {}
_SHELL_TOOLS = ("shell", "exec_command", "bash", "run_shell", "local_shell")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_AUTH_HDR_RE = re.compile(r"(?i)(authorization[\s:=]+(?:(?:bearer|basic|token)\s+))[^\s\"',;]+")
_SEC_RE = re.compile(
    r"(?i)((?:token|secret|password|passwd|cookie|authorization|api[_-]?key|bearer|private[_-]?key)"
    r"[\s=:\"']+)[^\s\"',;]+"
)
_TOK_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"sk-[A-Za-z0-9_-]{20,}|AIza[A-Za-z0-9_-]{25,}|xox[baprs]-[A-Za-z0-9-]{16,})\b"
)
_LSEC_RE = re.compile(r"\b(?=[A-Za-z0-9_-]*[A-Za-z])(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{32,}\b")
_MAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PH_RE = re.compile(r"(?<!\d)(?:\+?\d{1,3}[-.\s]?)?(?:1[3-9]\d{9}|\d{3}[-.\s]\d{3}[-.\s]\d{4})(?!\d)")
_HOME_RE = re.compile(r"/(?:Users|home)/[^/\s\"']+")


def _redact_text(text: str, max_len: int = 200) -> str:
    s = str(text or "")
    for h in sorted({str(Path.home()), str(Path.home().resolve())}, key=len, reverse=True):
        if h and h != "/":
            s = re.sub(re.escape(h) + r"(?=[/'\"\s]|$)", "~", s)
    s = _HOME_RE.sub("~", s)
    s = _AUTH_HDR_RE.sub(r"\1<redacted>", s)
    s = _SEC_RE.sub(r"\1<redacted>", s)
    s = _TOK_RE.sub("<token>", s)
    s = _MAIL_RE.sub("<email>", s)
    s = _PH_RE.sub("<phone>", s)
    s = _LSEC_RE.sub("<id>", s)
    return " ".join(s.split())[:max_len]


def _extract_cmd_head(args_raw) -> str:
    try:
        args = json.loads(args_raw) if isinstance(args_raw, str) else (args_raw or {})
    except (ValueError, TypeError):
        return ""
    if not isinstance(args, dict):
        return ""
    cmd = args.get("cmd") or args.get("command") or ""
    if isinstance(cmd, list):
        cmd = " ".join(str(x) for x in cmd)
    if not isinstance(cmd, str) or not cmd.strip():
        return ""
    tokens = cmd.strip().split()
    while tokens and _ENV_ASSIGN_RE.match(tokens[0]):
        tokens.pop(0)
    return _redact_text(" ".join(tokens[:2]), 40) if tokens else ""


def discover_transcripts(env, *, since_days: int = 14) -> list[Path]:
    """Return Codex rollout JSONL files modified within `since_days`."""
    import time  # noqa: PLC0415
    home = codex_home(env)
    if home.is_symlink():
        return []
    cutoff = time.time() - since_days * 86400
    found = []
    for sub in ("sessions", "archived_sessions"):
        root = home / sub
        if root.is_symlink() or not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if not (Path(dirpath) / d).is_symlink())
            for name in sorted(filenames):
                if not (name.startswith("rollout-") and name.endswith(".jsonl")):
                    continue
                p = Path(dirpath) / name
                if p.is_symlink() or not p.is_file():
                    continue
                try:
                    if p.stat().st_mtime >= cutoff:
                        found.append(p)
                except OSError:
                    continue
    return sorted(found)


def emit_events(path: Path, *, repo: str | None = None, subject_version: str = "") -> list[dict]:
    """Extract normalized, redacted signal events from one Codex rollout (PV-2, PV-3)."""
    meta = describe(path)
    session_id = meta.get("session_id") or path.stem
    derived_repo = repo if repo is not None else (Path(meta["cwd"]).name if meta.get("cwd") else "")
    call_info: dict[str, tuple[str, str]] = {}
    events: list[dict] = []
    after_agent_turn = False
    last_tool_kind: str | None = None
    has_wrap_ask = False

    for rec in read_jsonl(path):
        ts = rec.get("timestamp") if isinstance(rec.get("timestamp"), str) else ""
        t, p = rec.get("type"), rec.get("payload")
        if not isinstance(p, dict):
            continue
        if t == "event_msg":
            et = str(p.get("type") or "")
            if et == "turn_aborted" and p.get("reason") == "interrupted":
                events.append({
                    "at": ts, "host": "codex", "session": session_id, "repo": derived_repo,
                    "kind": "correction", "features": {"mech": "user_interrupt"},
                    "subject_version": subject_version,
                    "detail": "user interrupted agent turn",
                })
                after_agent_turn = False
                last_tool_kind = None
                has_wrap_ask = False
            elif et.endswith(APPROVAL_SUFFIX):
                tool_kind = et[: -len(APPROVAL_SUFFIX)] or "unknown"
                events.append({
                    "at": ts, "host": "codex", "session": session_id, "repo": derived_repo,
                    "kind": "permission", "features": {"tool": tool_kind, "mech": "permission"},
                    "subject_version": subject_version,
                    "detail": _redact_text(f"approval requested for {tool_kind}"),
                })
        elif t == "response_item":
            pt = p.get("type")
            if pt in ("function_call", "custom_tool_call"):
                cid = p.get("call_id") or p.get("id")
                name = str(p.get("name") or "unknown")
                raw_args = p.get("arguments") or p.get("input")
                if cid:
                    call_info[str(cid)] = (name, _extract_cmd_head(raw_args))
                after_agent_turn = True
                if name.startswith(QUESTION_TOOL_PREFIX):
                    last_tool_kind = "question"
                elif name == "ExitPlanMode":
                    last_tool_kind = "plan"
                else:
                    last_tool_kind = "other"
                has_wrap_ask = name.endswith("wrap_up") and bool(_parse_tool_args(raw_args).get("ask"))
            elif pt in ("function_call_output", "custom_tool_call_output"):
                cid = str(p.get("call_id") or p.get("id") or "")
                tname, chead = call_info.get(cid, ("unknown", ""))
                out_text = str(p.get("output") or "")
                is_shell = tname.lower() in _SHELL_TOOLS or "shell" in tname.lower() or "exec" in tname.lower()
                m = _NONZERO_EXIT_RE.search(out_text) if is_shell else None
                if m or p.get("is_error") is True:
                    feats = {"tool": tname, "error_class": "tool_error"}
                    if chead:
                        feats["command_head"] = chead
                    events.append({
                        "at": ts, "host": "codex", "session": session_id, "repo": derived_repo,
                        "kind": "tool_error",
                        "features": feats,
                        "subject_version": subject_version,
                        "detail": _redact_text(f"{tname}: {out_text}"),
                    })
            elif pt == "message" and p.get("role") == "assistant":
                if _text(p.get("content")).strip():
                    after_agent_turn = True
                    last_tool_kind = None
                    has_wrap_ask = False
            elif pt == "message" and p.get("role") == "user":
                text = _text(p.get("content")).lstrip()
                if not text or text.startswith(INJECTED_PREFIXES) \
                        or text.startswith(ATTACHMENT_PREFIXES):
                    continue
                if text.startswith(QUESTION_REPLY_PREFIX):
                    after_agent_turn = False
                    last_tool_kind = None
                    has_wrap_ask = False
                    continue
                stripped = text.strip()
                if (after_agent_turn and not has_wrap_ask
                        and last_tool_kind not in ("question", "plan")
                        and _is_short_reply(stripped)):
                    events.append({
                        "at": ts, "host": "codex", "session": session_id, "repo": derived_repo,
                        "kind": "nudge", "features": {"mech": "short_reply_after_stop"},
                        "subject_version": subject_version,
                        "detail": "short user reply after agent stop without structured question",
                    })
                after_agent_turn = False
                last_tool_kind = None
                has_wrap_ask = False
    return events
