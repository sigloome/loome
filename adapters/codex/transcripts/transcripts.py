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

import datetime as dt
import json
import os
import re
from pathlib import Path

QUESTION_TOOL_PREFIX = "request_user_input"
APPROVAL_SUFFIX = "_approval_request"
QUESTION_TAIL = 400
QUESTION_MARKS = ("?", "？")
QUESTION_MIN, ECHO_MIN = 4, 8
SENTENCE_END = re.compile(r"(?:[?？。!！]|\.(?=[\s*`]|$))[*`]*|(?=：|:\s)")
SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
# Interactive Codex session originators/sources checked on 2026-12-22 (codex-cli 0.178.0 / 0.179.0)
# across 435 local rollouts (217 interactive sessions / 556 user messages vs 218 exec/subagent
# sessions / 259 user messages): only `codex-tui` and `Codex Desktop` with string `source` in
# `("cli", "vscode")` hold person-typed turns; headless `codex_exec` / `source == "exec"` and
# subagent rollouts (`source` dict) are excluded.
CHECKED_ORIGINATORS = ("codex-tui", "Codex Desktop")
CHECKED_SOURCES = ("cli", "vscode")
# Host-injected user items: never typed by the human.
INJECTED_PREFIXES = ("# AGENTS.md instructions", "<environment_context", "<user_instructions",
                     "Side conversation boundary")
# Answer to request_user_input: already counted as a question round.
QUESTION_REPLY_PREFIX = "<send_user_message_question_reply>"
# Desktop attachments that accompany a human turn.
ATTACHMENT_PREFIXES = ("# Files mentioned by the user", "# Selected text",
                       "# Response annotations", "# Browser comments")
_USER_INJECTED_PREFIXES = (
    *INJECTED_PREFIXES,
    QUESTION_REPLY_PREFIX,
    "<codex_internal_context",
    "<skills_instructions",
    "<permissions",
    "<collaboration_mode",
    "<turn_aborted",
    "<user_action",
    "<task-notification",
)


def codex_home(env) -> Path:
    value = env.get("CODEX_HOME")
    return Path(value).expanduser() if value else Path(env.get("HOME") or os.path.expanduser("~")) / ".codex"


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


def _assistant_text(content) -> str:
    """Extract assistant text preserving line breaks between content blocks for `human_turns()`."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            x.get("text", "")
            for x in content
            if isinstance(x, dict) and x.get("type") in (None, "text", "output_text")
        ]
        return "\n".join(p for p in parts if isinstance(p, str))
    return ""


def _user_text(content) -> str:
    """Extract human-typed user text per block, rejecting injected blocks and dropping attachment blocks."""
    if isinstance(content, str):
        blocks = [content]
    elif isinstance(content, list):
        blocks = [
            x.get("text", "")
            for x in content
            if isinstance(x, dict) and x.get("type") in (None, "text", "input_text")
            and isinstance(x.get("text"), str)
        ]
    else:
        return ""
    kept: list[str] = []
    for block in blocks:
        stripped = block.lstrip()
        if not stripped:
            continue
        if stripped.startswith(_USER_INJECTED_PREFIXES):
            return ""
        if stripped.startswith(ATTACHMENT_PREFIXES):
            continue
        kept.append(block)
    return "\n".join(kept)


def _safe_rollout(home: Path, candidate: Path) -> bool:
    """True only when `candidate` and every segment below `home` are non-symlinks inside `home`."""
    try:
        if home.is_symlink():
            return False
        home_res = home.resolve()
        cur = candidate
        while True:
            if cur.is_symlink():
                return False
            if cur == home:
                break
            if cur.parent == cur:
                return False
            cur = cur.parent
        return candidate.is_file() and candidate.resolve().is_relative_to(home_res)
    except OSError:
        return False


def _when(rec: dict) -> dt.datetime | None:
    raw = rec.get("timestamp")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        at = dt.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else None


def _plain(line: str) -> str:
    """A line without list marks, emphasis and extra spaces."""
    return " ".join(re.sub(r"^\s*(?:\d+[.)]|[-#]+)\s+|[*`]", "", line).split())


def _questions(payload: dict) -> list[tuple[str, list[str]]]:
    """Questions asked via `request_user_input*`, each with the labels of its offered options."""
    try:
        args = json.loads(payload.get("arguments") or "{}")
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(args, dict):
        return []
    qs = args.get("questions")
    if not isinstance(qs, list):
        return []
    out: list[tuple[str, list[str]]] = []
    for q in qs:
        if not isinstance(q, dict):
            continue
        text = q.get("question")
        if not isinstance(text, str) or not text.strip():
            continue
        raw_opts = q.get("options")
        labels: list[str] = []
        if isinstance(raw_opts, list):
            for opt in raw_opts:
                if isinstance(opt, dict) and opt.get("label"):
                    labels.append(str(opt["label"]))
                elif isinstance(opt, str) and opt.strip():
                    labels.append(opt.strip())
        out.append((text, labels))
    return out


def _shown(content: str, questions: list[tuple[str, list[str]]]) -> str:
    asked = [" ".join([text, *(f"[{label}]" for label in labels)]) for text, labels in questions]
    return "\n".join(part for part in (content, *asked) if part.strip())


def _agent_lines(content: str, questions: list[tuple[str, list[str]]]) -> set[str]:
    lines = {_plain(line) for text in (content, *(q for q, _ in questions)) for line in text.splitlines()}
    return {line for line in lines if len(line) >= (QUESTION_MIN if line.endswith(QUESTION_MARKS) else ECHO_MIN)}


def _echoes(text: str, agent_lines: set[str]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    start = 0
    for line in text.splitlines(keepends=True):
        ends = [len(line.rstrip()), *(m.end() for m in reversed(list(SENTENCE_END.finditer(line))))]
        out += [(start, start + end) for end in ends if _plain(line[:end]) in agent_lines][:1]
        start += len(line)
    return out


def human_turns(session_id: str, env) -> list[dict]:
    """Messages a person typed in an interactive Codex session (`codex-tui` or `Codex Desktop`).

    Excludes headless `codex exec` (`source == "exec"` / `originator == "codex_exec"`),
    subagent rollouts (`source` is a dict), and host-injected/attachment user items.
    """
    home = codex_home(env)
    out: list[dict] = []
    for path in locate(session_id, env):
        if not _safe_rollout(home, path):
            continue
        checked: bool | None = None
        replies: list[tuple[dt.datetime, str]] = []
        agent_lines: set[str] = set()
        last: dt.datetime | None = None
        file_turns: list[dict] = []
        for rec in read_jsonl(path):
            t, p = rec.get("type"), rec.get("payload")
            if not isinstance(p, dict):
                continue
            if t == "session_meta":
                orig = p.get("originator")
                src = p.get("source")
                raw_id, raw_sid = p.get("id"), p.get("session_id")
                if raw_id is not None and raw_sid is not None and raw_id != raw_sid:
                    valid = False
                else:
                    sid = raw_id if raw_id is not None else raw_sid
                    valid = (
                        orig in CHECKED_ORIGINATORS
                        and isinstance(src, str)
                        and src in CHECKED_SOURCES
                        and isinstance(sid, str)
                        and sid == session_id
                    )
                checked = valid if checked is None else (checked and valid)
                continue
            at = _when(rec)
            if at is None or t != "response_item":
                continue
            pt = p.get("type")
            if pt == "message" and p.get("role") == "assistant":
                txt = _assistant_text(p.get("content"))
                if txt.strip():
                    agent_lines |= _agent_lines(txt, ())
                    replies.append((at, txt))
            elif pt in ("function_call", "custom_tool_call") and str(p.get("name") or "").startswith(QUESTION_TOOL_PREFIX):
                qs = _questions(p)
                if qs:
                    agent_lines |= _agent_lines("", qs)
                    shown = _shown("", qs)
                    if shown:
                        replies.append((at, shown))
            elif pt == "message" and p.get("role") == "user":
                text = _user_text(p.get("content"))
                if not text.strip():
                    continue
                seen = [(then, shown) for then, shown in replies if then <= at]
                before = "\n\n".join(shown for then, shown in seen if last is None or then > last) or (seen[-1][1] if seen else "")
                last = at
                file_turns.append({
                    "text": text,
                    "echoes": _echoes(text, agent_lines),
                    "at": rec["timestamp"],
                    "before": before,
                    "queued": False,
                })
        if checked is True:
            out.extend(file_turns)
    return out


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

_NONZERO_EXIT_RE = re.compile(r"(?:^|\n)\s*(?:Process exited with code|exit code[: ]+)\s*([1-9]\d*)", re.I)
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


def session_roots(env) -> list[Path]:
    """Where `discover_transcripts` looks: a caller that must miss nothing checks that all of it can be read."""
    home = codex_home(env)
    return [home] if home.is_symlink() else [home / "sessions", home / "archived_sessions"]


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
                if cid:
                    call_info[str(cid)] = (str(p.get("name") or "unknown"), _extract_cmd_head(p.get("arguments")))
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
    return events


_TEL_MAX_API_MS = 600_000
_TEL_MAX_TOOL_MS = 600_000
_TEL_MAX_HUMAN_MS = 1_800_000


def _tel_ts_ms(raw) -> int | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return int(parsed.timestamp() * 1000)


def _tel_int(val) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return 0
    return max(0, int(val))


def discover_telemetry_files(env) -> list[tuple[str, str, Path]]:
    """Return `(host, session_id, path)` for Codex rollout transcripts under `sessions/`."""
    home = codex_home(env)
    if home.is_symlink():
        return []
    root = home / "sessions"
    if root.is_symlink() or not root.is_dir():
        return []
    out: list[tuple[str, str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not (Path(dirpath) / d).is_symlink())
        for fname in sorted(filenames):
            if not (fname.startswith("rollout-") and fname.endswith(".jsonl")):
                continue
            p = Path(dirpath) / fname
            if p.is_symlink() or not p.is_file():
                continue
            name = p.stem
            # rollout-YYYY-MM-DDTHH-MM-SS-<session_id>
            parts = name.split("-")
            sid = "-".join(parts[6:]) if len(parts) > 6 else name
            if not SESSION_ID.match(sid):
                sid = name[:128]
            out.append(("codex", sid, p))
    return sorted(out, key=lambda item: str(item[2]))


def parse_telemetry_line(rec: dict, state: dict) -> list[dict]:
    """Parse one Codex rollout JSONL line into normalized telemetry events."""
    ts_ms = _tel_ts_ms(rec.get("timestamp"))
    if ts_ms is None:
        return []
    t = rec.get("type")
    p = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
    last_ts = state.get("last_ts_ms")
    last_kind = state.get("last_kind")
    events: list[dict] = []

    if t == "turn_context":
        raw_model = p.get("model")
        if isinstance(raw_model, str) and raw_model.strip():
            state["last_model"] = raw_model.strip()
        state["api_turn_start_ms"] = ts_ms
        state["last_kind"] = "turn_start"
        state["last_ts_ms"] = ts_ms
        return events

    if t == "event_msg":
        et = str(p.get("type") or "")
        if et == "token_count":
            info = p.get("info") if isinstance(p.get("info"), dict) else {}
            last_usage = info.get("last_token_usage") if isinstance(info.get("last_token_usage"), dict) else None
            total_usage = info.get("total_token_usage") if isinstance(info.get("total_token_usage"), dict) else None
            prev_total = state.get("codex_prev_total") if isinstance(state.get("codex_prev_total"), dict) else {}
            new_total = (
                {
                    "input_tokens": _tel_int(total_usage.get("input_tokens")),
                    "output_tokens": _tel_int(total_usage.get("output_tokens")),
                    "cached_input_tokens": _tel_int(total_usage.get("cached_input_tokens")),
                    "cache_write_input_tokens": _tel_int(total_usage.get("cache_write_input_tokens")),
                }
                if total_usage
                else None
            )
            if new_total is not None and prev_total and new_total == prev_total:
                state["tail_seeked"] = False
                return events
            if last_usage is None and new_total is None:
                return events
            raw_in = out_tok = cache_read = cache_write = 0
            if last_usage:
                raw_in = _tel_int(last_usage.get("input_tokens"))
                out_tok = _tel_int(last_usage.get("output_tokens"))
                cache_read = _tel_int(last_usage.get("cached_input_tokens"))
                cache_write = _tel_int(last_usage.get("cache_write_input_tokens"))
                if state.get("tail_seeked"):
                    state["tail_seeked"] = False
            elif new_total is not None:
                if not prev_total and state.get("tail_seeked"):
                    state["codex_prev_total"] = new_total
                    state["tail_seeked"] = False
                    state.pop("api_turn_start_ms", None)
                    return events
                raw_in = max(0, new_total["input_tokens"] - _tel_int(prev_total.get("input_tokens")))
                out_tok = max(0, new_total["output_tokens"] - _tel_int(prev_total.get("output_tokens")))
                cache_read = max(0, new_total["cached_input_tokens"] - _tel_int(prev_total.get("cached_input_tokens")))
                cache_write = max(0, new_total["cache_write_input_tokens"] - _tel_int(prev_total.get("cache_write_input_tokens")))
            if new_total is not None:
                state["codex_prev_total"] = new_total
            # OpenAI convention: cached_input_tokens is a subset of input_tokens.
            uncached_in = max(0, raw_in - cache_read)
            ctx_tok = raw_in + cache_write
            if not (uncached_in or out_tok or cache_read or cache_write):
                return events
            pending_tc = _tel_int(state.get("pending_turn_tool_calls"))
            state["pending_turn_tool_calls"] = 0
            start_ms = state.pop("api_turn_start_ms", None)
            duration_ms = 0
            if isinstance(start_ms, int):
                delta = ts_ms - start_ms
                if 0 < delta <= _TEL_MAX_API_MS:
                    duration_ms = delta
            ordinal = rec.get("ordinal")
            events.append({
                "ts_ms": ts_ms,
                "kind": "api",
                "model": state.get("last_model"),
                "dedup_key": f"ord:{ordinal}" if isinstance(ordinal, int) and not isinstance(ordinal, bool) else f"tc:{ts_ms}:{raw_in}:{out_tok}",
                "duration_ms": duration_ms,
                "input_tokens": uncached_in,
                "output_tokens": out_tok,
                "cache_read_tokens": cache_read,
                "cache_write_tokens": cache_write,
                "context_tokens": ctx_tok,
                "tool_calls": pending_tc,
            })
            state["last_kind"] = "api"
            state["last_ts_ms"] = ts_ms
        elif et == "task_started":
            state["api_turn_start_ms"] = ts_ms
            state["last_kind"] = "turn_start"
            state["last_ts_ms"] = ts_ms
        return events

    if t == "response_item":
        pt = str(p.get("type") or "")
        if pt in ("function_call", "custom_tool_call"):
            state["pending_turn_tool_calls"] = _tel_int(state.get("pending_turn_tool_calls")) + 1
            cid = p.get("call_id") or p.get("id")
            if cid:
                call_map = state.setdefault("call_names", {})
                call_map[str(cid)] = str(p.get("name") or "")
                if len(call_map) > 256:
                    keys = list(call_map.keys())[-128:]
                    state["call_names"] = {k: call_map[k] for k in keys}
            state["last_kind"] = "tool_call"
            state["last_ts_ms"] = ts_ms
        elif pt in ("function_call_output", "custom_tool_call_output"):
            cid = str(p.get("call_id") or p.get("id") or "")
            tool_name = (state.get("call_names") or {}).get(cid) or None
            duration_ms = 0
            if isinstance(last_ts, int) and last_kind in ("tool_call", "api", "tool"):
                delta = ts_ms - last_ts
                if 0 < delta <= _TEL_MAX_TOOL_MS:
                    duration_ms = delta
            events.append({
                "ts_ms": ts_ms,
                "kind": "tool",
                "tool_name": tool_name,
                "duration_ms": duration_ms,
            })
            state["api_turn_start_ms"] = ts_ms
            state["last_kind"] = "tool"
            state["last_ts_ms"] = ts_ms
        elif pt == "message" and p.get("role") == "user":
            if _user_text(p.get("content")):
                duration_ms = 0
                if isinstance(last_ts, int) and last_kind in ("api", "tool"):
                    delta = ts_ms - last_ts
                    if 0 < delta <= _TEL_MAX_HUMAN_MS:
                        duration_ms = delta
                events.append({
                    "ts_ms": ts_ms,
                    "kind": "human",
                    "duration_ms": duration_ms,
                })
                state["api_turn_start_ms"] = ts_ms
                state["last_kind"] = "human"
                state["last_ts_ms"] = ts_ms
    return events
