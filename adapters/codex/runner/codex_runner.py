"""Codex headless runner (`codex exec`) implementing core/runner."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from core.runner.port import RunnerRequest, RunnerResult


class CodexRunner:
    """Builds `codex exec` commands and parses JSONL output."""

    host = "codex"

    def build_argv(self, request: RunnerRequest, binary: Path | str | None = None) -> list[str]:
        return self._argv(request, request.resume_session_id, binary)

    def build_resume_argv(
        self, session_id: str, prompt: str, request: RunnerRequest, binary: Path | str | None = None
    ) -> list[str]:
        """Resume `session_id` with `prompt`, keeping the start's model and config flags."""
        return self._argv(replace(request, prompt=prompt), session_id, binary)

    def _argv(self, request: RunnerRequest, resume_id: str | None, binary: Path | str | None) -> list[str]:
        exe = str(binary) if binary is not None else "codex"
        argv = [exe, "exec", "--json", "-C", str(request.cwd)]
        if request.model:
            argv.extend(["-m", request.model])
        write = request.write_access
        if write is None:  # not stated: infer from the requested tools
            write = any(t in ("Edit", "Write", "Bash") for t in request.tools)
        sandbox = "workspace-write" if write else "read-only"
        argv.extend(["--sandbox", sandbox])
        for directory in request.add_dirs:
            argv.extend(["--add-dir", str(directory)])
        prompt = request.prompt
        if request.slash_command:
            prompt = f"{request.slash_command} {prompt}".strip()
        if request.system_prompt:
            prompt = f"{request.system_prompt}\n\n{prompt}"
        # Exec-level flags (-C, -m, --sandbox, --add-dir) precede the `resume` subcommand.
        if resume_id:
            argv.extend(["resume", resume_id])
        argv.extend(["--", prompt])
        return argv

    def parse_output(self, stdout: str, exit_code: int = 0) -> RunnerResult:
        return parse_jsonl(stdout.splitlines(), exit_code=exit_code)


def parse_jsonl(lines: Iterable[str], exit_code: int = 0) -> RunnerResult:
    """Parse `codex exec --json` JSONL events into a RunnerResult."""
    session_id = None
    messages: list[str] = []
    usage: dict = {}
    errors: list[str] = []
    error_code = ""
    quota_info: tuple[str | None, str | None] | None = None
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "thread.started" and isinstance(event.get("thread_id"), str):
            session_id = event["thread_id"]
        elif kind == "item.completed":
            item = event.get("item") or {}
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                messages.append(item["text"])
        elif kind == "turn.completed" and isinstance(event.get("usage"), dict):
            usage = event["usage"]
        elif kind in ("error", "turn.failed"):
            err = event.get("error")
            err_msg = err.get("message") if isinstance(err, dict) else (err if isinstance(err, str) else None)
            msg, code = _service_error(event)
            msg = msg or event.get("message") or err_msg or "codex exec failed"
            error_code = code or error_code
            if str(msg) not in errors:  # `error` and `turn.failed` repeat the same failure
                errors.append(str(msg))
            found = _quota_stop(event)
            if found is not None:
                quota_info = found
    is_error = bool(exit_code) or bool(errors)
    text = "\n\n".join(m for m in messages if m)
    status = "failed" if is_error else "done"
    resume_after = quota_window = None
    if quota_info is not None:
        status = "quota"
        resume_after, quota_window = quota_info
    return RunnerResult(
        text=text,
        session_id=session_id,
        exit_code=exit_code,
        is_error=is_error,
        usage=usage,
        error_message="; ".join(errors),
        error_code=error_code,
        status=status,
        resume_after=resume_after,
        quota_window=quota_window,
    )


# Machine codes Codex uses for exhausted subscription limits (error `type`/`code` fields).
QUOTA_CODES = frozenset({"usage_limit_reached", "usage_limit_exceeded", "rate_limit_exceeded"})
_WEEK_SECONDS = 6 * 24 * 3600
_WINDOW_BY_MINUTES = {300: "5h", 10080: "weekly"}


def _error_objects(event: dict) -> list[dict]:
    """Candidate dicts carrying error codes: the event, its `error`, and JSON bodies in message strings."""
    out: list[dict] = []
    stack: list = [event]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            out.append(cur)
            stack.extend(v for k, v in cur.items() if k in ("error", "codex_error_info", "body"))
        elif isinstance(cur, str) and cur.lstrip().startswith("{"):
            try:
                stack.append(json.loads(cur))
            except ValueError:
                pass
    # Message strings may embed a JSON body (e.g. {"error": {"type": ...}}).
    for obj in list(out):
        msg = obj.get("message")
        if isinstance(msg, str) and msg.lstrip().startswith("{"):
            try:
                inner = json.loads(msg)
            except ValueError:
                continue
            if isinstance(inner, dict):
                out.append(inner)
                if isinstance(inner.get("error"), dict):
                    out.append(inner["error"])
    return out


def _service_error(event: dict) -> tuple[str, str]:
    """(sentence, machine code) of the service error Codex embeds as a JSON string; empty when there is none."""
    for obj in _error_objects(event):
        msg, code = obj.get("message"), obj.get("code")
        if isinstance(code, str) and code and isinstance(msg, str) and not msg.lstrip().startswith("{"):
            return msg, code
    return "", ""


def _quota_stop(event: dict, now: datetime | None = None) -> tuple[str | None, str | None] | None:
    """Return (resume_after ISO UTC, window) when the error event is a structured quota stop."""
    objs = _error_objects(event)
    codes = set()
    for obj in objs:
        for key in ("type", "code"):
            val = obj.get(key)
            if isinstance(val, str):
                codes.add(val)
        info = obj.get("codex_error_info")
        if isinstance(info, str):
            codes.add(info)
        elif isinstance(info, dict):
            codes.update(k for k in info if isinstance(k, str))
    if not codes & QUOTA_CODES:
        return None
    now = now or datetime.now(timezone.utc)
    reset: datetime | None = None
    minutes = None
    for obj in objs:
        at = obj.get("resets_at")
        secs = obj.get("resets_in_seconds")
        if isinstance(at, (int, float)) and not isinstance(at, bool):
            reset = datetime.fromtimestamp(at, timezone.utc)
        elif isinstance(secs, (int, float)) and not isinstance(secs, bool):
            reset = now + timedelta(seconds=secs)
        if reset is not None:
            minutes = obj.get("window_minutes")
            break
    if reset is None:
        return None, None
    # The window comes from `window_minutes` when present; the reset distance is only a fallback.
    window = None
    if isinstance(minutes, (int, float)) and not isinstance(minutes, bool):
        window = _WINDOW_BY_MINUTES.get(int(minutes))
    if window is None:
        window = "weekly" if (reset - now).total_seconds() > _WEEK_SECONDS else "5h"
    return reset.strftime("%Y-%m-%dT%H:%M:%SZ"), window
