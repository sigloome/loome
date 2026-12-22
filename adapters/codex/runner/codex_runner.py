"""Codex headless runner (`codex exec`) implementing core/runner."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from core.runner.port import Preflight, RunnerRequest, RunnerResult


def _resolve_configured_bin(configured: str) -> Path | None:
    """Resolve `LOOME_CODEX_BIN`: bare binary names look up PATH; paths expand `~`."""
    if os.sep not in configured and (os.altsep is None or os.altsep not in configured):
        found = shutil.which(configured)
        return Path(found).expanduser() if found else None
    return Path(configured).expanduser()


def _in_git_repo(cwd: Path) -> bool:
    """True when `cwd` or any ancestor contains a `.git` entry."""
    return any(os.path.lexists(p / ".git") for p in (cwd, *cwd.parents))


class CodexRunner:
    """Builds `codex exec` commands and parses JSONL output."""

    host = "codex"
    supports_read_only = True
    read_only_tools: tuple[str, ...] = ()

    @staticmethod
    def binary() -> str:
        """Path of the host binary: $LOOME_CODEX_BIN, else the one on PATH."""
        configured = os.environ.get("LOOME_CODEX_BIN")
        if configured:
            resolved = _resolve_configured_bin(configured)
            return str(resolved) if resolved is not None else configured
        return shutil.which("codex") or "codex"

    def job_env(self) -> dict[str, str]:
        """Environment an unattended job needs to find this host (resolved at print time)."""
        configured = os.environ.get("LOOME_CODEX_BIN")
        if configured:
            resolved = _resolve_configured_bin(configured)
            return {"LOOME_CODEX_BIN": str(resolved.resolve())} if resolved else {}
        found = shutil.which("codex")
        return {"LOOME_CODEX_BIN": str(Path(found).expanduser().resolve())} if found else {}

    def build_argv(self, request: RunnerRequest, binary: Path | str | None = None) -> list[str]:
        return self._argv(request, request.resume_session_id, binary)

    def build_resume_argv(
        self, session_id: str, prompt: str, request: RunnerRequest, binary: Path | str | None = None
    ) -> list[str]:
        """Resume `session_id` with `prompt`, keeping the start's model and config flags."""
        return self._argv(replace(request, prompt=prompt), session_id, binary)

    def _argv(self, request: RunnerRequest, resume_id: str | None, binary: Path | str | None) -> list[str]:
        from core.runner.port import UnsupportedRequest

        if request.allowed_tools:
            raise UnsupportedRequest("cannot enforce allowed_tools")
        write = request.write_access
        if write is None:  # not stated: infer from the requested tools
            write = any(t in ("Edit", "Write", "Bash") for t in request.tools)
        if not write and request.slash_command:
            raise UnsupportedRequest("cannot run slash_command in read-only mode")
        if not write and request.add_dirs:
            raise UnsupportedRequest("cannot grant writable add_dirs in read-only mode")
        exe = str(binary) if binary is not None else self.binary()
        argv = [exe, "exec", "--json", "-C", str(request.cwd)]
        if request.model:
            argv.extend(["-m", request.model])
        if request.write_access is True:
            # D-02a97955: explicit write_access=True runs use danger-full-access (autopilot item/repro
            # runs use a remote-stripped clone; standalone `run start` / `--scheduled` runs execute
            # in `--cwd`) unless sandbox=True opts back into workspace-write.
            sandbox = "workspace-write" if request.sandbox else "danger-full-access"
        elif write:
            # Inferred write access (write_access is None with write tools) stays sandboxed.
            sandbox = "workspace-write"
        else:
            sandbox = "read-only"
        argv.extend(["--sandbox", sandbox])
        if not write:
            # Read-only isolation: skip $CODEX_HOME/config.toml (MCP servers run outside the
            # sandbox) and execpolicy .rules files (allow rules run commands outside the sandbox).
            argv.extend(["--ignore-user-config", "--ignore-rules"])
            if not resume_id:
                argv.append("--no-subagents")
        if not request.persist_session:
            argv.append("--ephemeral")
        if not write or not _in_git_repo(request.cwd):
            argv.append("--skip-git-repo-check")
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

    def parse_error_stream(self, stderr: str) -> str:
        """Classify structured or CLI-stream transport errors on stderr."""
        return _transport_code(stderr)

    def preflight(self, request: RunnerRequest) -> Preflight:
        """`codex login status` (its exit code; no model quota, no output kept) with a short timeout; the core caches
        a pass for a few minutes. The model catalog is not consulted: it lists models an account rejects. The
        configured model, the billing state and the network have no status command and pass."""
        try:
            login = subprocess.run([self.binary(), "login", "status"], capture_output=True,
                                   text=True, timeout=10, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return Preflight()
        return Preflight() if login.returncode == 0 else Preflight(False, "config", "logged_out")


# A partial JSONL stream may have no thread id, usage or final message. A tool start
# alone is enough evidence to prevent replaying the initial prompt on another host.
_TOOL_ITEMS = frozenset({
    "command_execution", "file_change", "mcp_tool_call", "dynamic_tool_call", "collab_tool_call",
    "web_search", "image_generation", "function_call", "custom_tool_call",
})


def parse_jsonl(lines: Iterable[str], exit_code: int = 0) -> RunnerResult:
    """Parse `codex exec --json` JSONL events into a RunnerResult."""
    session_id = None
    messages: list[str] = []
    tool_calls: list[str] = []
    seen_tools: set[str] = set()
    usage: dict = {}
    errors: list[str] = []
    terminal_failure = False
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
        elif kind in ("item.started", "item.updated", "item.completed"):
            item = event.get("item")
            if not isinstance(item, dict):
                continue
            name, uid = item.get("type"), item.get("id")
            if isinstance(name, str) and name in _TOOL_ITEMS:
                if isinstance(uid, str) and uid:
                    if uid in seen_tools:
                        continue
                    seen_tools.add(uid)
                tool_calls.append(name)
            elif kind == "item.completed" and name == "agent_message" and isinstance(item.get("text"), str):
                messages.append(item["text"])
        elif kind == "turn.completed":
            if isinstance(event.get("usage"), dict):
                usage = event["usage"]
            # A transport retry can emit a diagnostic before the same turn succeeds.
            # Keep explicit failures, quota signals and nonzero exits authoritative.
            if not exit_code and not terminal_failure and quota_info is None:
                error_code = ""
                errors.clear()
        elif kind in ("error", "turn.failed"):
            terminal_failure |= kind == "turn.failed"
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
        tool_calls=tuple(tool_calls),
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
_TRANSPORT_RE = re.compile(
    r"tls handshake eof|stream disconnected before completion|connection reset by peer|"
    r"unexpected eof|socket hang up|\b(?:econnreset|etimedout|econnrefused|epipe|enetunreach|eai_again)\b",
    re.IGNORECASE,
)
_CODE_ALIASES = {
    "authentication_error": "auth_error",
    "invalid_api_key": "auth_error",
    "unauthorized": "auth_error",
    "unsupported_model": "unsupported_model",
    "api_connection_error": "transient_network",
    "connection_error": "transient_network",
    "network_error": "transient_network",
    "transport_error": "transient_network",
    "stream_disconnected": "transient_network",
    "econnreset": "transient_network",
    "etimedout": "transient_network",
    "econnrefused": "transient_network",
    "epipe": "transient_network",
    "enetunreach": "transient_network",
    "eai_again": "transient_network",
}


def _transport_code(text: object) -> str:
    return "transient_network" if isinstance(text, str) and _TRANSPORT_RE.search(text) else ""


def _parse_reset_ts(value: object) -> datetime | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        secs = value / 1000.0 if value > 1e11 else float(value)
        try:
            return datetime.fromtimestamp(secs, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        try:
            return _parse_reset_ts(float(text))
        except ValueError:
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
            return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    return None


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
    fallback = ""
    transport_msg = ""
    for obj in _error_objects(event):
        msg, code = obj.get("message"), obj.get("code")
        if not code and obj.get("type") in ("billing_error", "billing_hard_limit_reached",
                                            "insufficient_quota", "service_unavailable", "overloaded_error",
                                            "authentication_error", "api_connection_error", "connection_error"):
            code = obj["type"]
        if isinstance(code, str) and code:
            mapped = _CODE_ALIASES.get(code.lower(), code)
            if isinstance(msg, str) and msg and not msg.lstrip().startswith("{"):
                return msg, mapped
            fallback = fallback or mapped
        elif not transport_msg and isinstance(msg, str) and _transport_code(msg):
            transport_msg = msg
    if fallback:
        return "", fallback
    if transport_msg:
        return transport_msg, "transient_network"
    return "", ""


def _quota_stop(event: dict, now: datetime | None = None) -> tuple[str | None, str | None] | None:
    """Return (resume_after ISO UTC, window) when the error event is a structured quota stop."""
    objs = _error_objects(event)
    codes = set()
    is_429 = False
    for obj in objs:
        for key in ("type", "code"):
            val = obj.get(key)
            if isinstance(val, str):
                codes.add(val)
        if obj.get("status_code") == 429 or obj.get("http_status") == 429:
            is_429 = True
        info = obj.get("codex_error_info")
        if isinstance(info, str):
            codes.add(info)
        elif isinstance(info, dict):
            codes.update(k for k in info if isinstance(k, str))
    if not (codes & QUOTA_CODES) and not is_429:
        return None
    now = now or datetime.now(timezone.utc)
    reset: datetime | None = None
    minutes = None
    for obj in objs:
        for key in ("resets_at", "reset_at", "resetsAt", "resetAt"):
            reset = _parse_reset_ts(obj.get(key))
            if reset is not None:
                break
        if reset is None:
            for key in ("resets_in_seconds", "retry_after", "retry_after_seconds"):
                secs = obj.get(key)
                if isinstance(secs, str):
                    try:
                        secs = float(secs.strip())
                    except ValueError:
                        secs = None
                if isinstance(secs, (int, float)) and not isinstance(secs, bool) and secs >= 0:
                    reset = now + timedelta(seconds=float(secs))
                    break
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
