"""Claude Code headless runner (`claude -p`) implementing core/runner."""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from core.runner.port import RunnerRequest, RunnerResult


# Tools of a sandboxed development run (the adapter maps the host-neutral `sandbox` + `write_access`).
DEV_TOOLS = ("Bash", "Edit", "Write", "Read", "Grep", "Glob")


class ClaudeRunner:
    """Builds `claude -p` commands and parses `stream-json` output."""

    host = "claude-code"
    assigns_session_id = True  # `--session-id` lets the scheduler record the session before launch
    read_only_tools = ("Read", "Grep", "Glob")  # tools of a restricted run that can only read files in its cwd

    def build_argv(self, request: RunnerRequest, binary: Path | str | None = None) -> list[str]:
        exe = str(binary) if binary is not None else self.binary()
        argv = [exe, "-p"]
        if request.restricted:
            argv.append("--restricted")
        if request.strict_mcp_config:
            argv.append("--strict-mcp-config")
        argv.extend(["--setting-sources", ",".join(request.setting_sources)])
        argv.extend([
            "--permission-mode", "dontAsk",
            "--permission-prompts", "none",
            "--system-prompt-snapshot", "off",
            "--output-format", "stream-json",
            "--verbose",
            "--model", request.model or "sonnet",
        ])
        if request.resume_session_id:
            # Resume keeps every flag above (model, settings, tools) so the prompt cache still hits.
            argv.extend(["--resume", request.resume_session_id])
        elif not request.persist_session:
            argv.append("--no-session-persistence")
        elif request.session_id:
            argv.extend(["--session-id", request.session_id])
        argv.extend(["--tools", ",".join(self._tools(request))])
        for plugin in request.plugin_dirs:
            argv.extend(["--plugin-dir", str(plugin)])
        if request.disable_slash_commands and not request.plugin_dirs and not request.slash_command:
            argv.append("--disable-slash-commands")
        for directory in request.add_dirs:
            argv.extend(["--add-dir", str(directory)])
        if request.mcp_config:
            argv.extend(["--mcp-config", json.dumps(request.mcp_config)])
        settings = dict(request.settings or {})
        if request.sandbox:
            # Sandboxed Bash is auto-allowed; a command that tries to leave the sandbox is not
            # retried unsandboxed, so `dontAsk` denies it.
            settings["sandbox"] = {**(settings.get("sandbox") or {}), "enabled": True,
                                   "allowUnsandboxedCommands": False, "autoAllowBashIfSandboxed": True}
        if settings:
            argv.extend(["--settings", json.dumps(settings)])
        allowed = self._allowed(request)
        if allowed:
            argv.extend(["--allowedTools", ",".join(allowed)])
        denied = self._denied(request)
        if denied:
            argv.extend(["--disallowedTools", ",".join(denied)])
        if request.system_prompt:
            argv.extend(["--append-system-prompt", request.system_prompt])
        prompt = f"{request.slash_command} {request.prompt}".strip() if request.slash_command else request.prompt
        argv.extend(["--", prompt])
        return argv

    @staticmethod
    def binary() -> str:
        """Absolute path of the host binary: $LOOME_CLAUDE_BIN, else the one on PATH (launchd has a
        minimal PATH, so an unattended job gets the path resolved when its job file was printed)."""
        return os.environ.get("LOOME_CLAUDE_BIN") or shutil.which("claude") or "claude"

    def job_env(self) -> dict[str, str]:
        """Environment an unattended job needs to find this host (resolved at print time)."""
        path = os.environ.get("LOOME_CLAUDE_BIN") or shutil.which("claude")
        return {"LOOME_CLAUDE_BIN": str(Path(path).resolve())} if path else {}

    @staticmethod
    def _tools(request: RunnerRequest) -> tuple[str, ...]:
        """A sandboxed run with write access gets the development tools unless it names its own."""
        if request.sandbox and request.write_access and not request.tools:
            return DEV_TOOLS
        return request.tools

    @staticmethod
    def _allowed(request: RunnerRequest) -> tuple[str, ...]:
        """File edits are allowed inside the working directory only; Bash is covered by the sandbox."""
        allowed = tuple(request.allowed_tools)
        if request.sandbox and request.write_access:
            root = str(Path(request.cwd).resolve())
            allowed += (f"Edit(/{root}/**)", f"Write(/{root}/**)")
        return allowed

    @staticmethod
    def _denied(request: RunnerRequest) -> tuple[str, ...]:
        """The edit tools never touch the repository metadata of the working directory (hooks and
        config there run outside the sandbox later); commits go through sandboxed Bash."""
        if request.sandbox and request.write_access:
            root = str(Path(request.cwd).resolve())
            return (f"Edit(/{root}/.git/**)", f"Write(/{root}/.git/**)")
        return ()

    def build_resume_argv(
        self, session_id: str, prompt: str, request: RunnerRequest, binary: Path | str | None = None
    ) -> list[str]:
        """Same configuration as the original start, resuming `session_id` with a new prompt."""
        return self.build_argv(replace(request, resume_session_id=session_id, prompt=prompt), binary)

    def parse_output(self, stdout: str, exit_code: int = 0) -> RunnerResult:
        return parse_stream(stdout.splitlines(), exit_code=exit_code)


# rateLimitType values (structural enum of the CLI) -> quota window names.
_WINDOWS = {"five_hour": "5h"}


def window_for(rate_limit_type: Any) -> str | None:
    """Map a `rateLimitType` value to `5h` or `weekly`; unknown types give None."""
    if not isinstance(rate_limit_type, str):
        return None
    if rate_limit_type in _WINDOWS:
        return _WINDOWS[rate_limit_type]
    if rate_limit_type == "seven_day" or rate_limit_type.startswith("seven_day_"):
        return "weekly"
    return None


def _is_exact_key(key: Any) -> bool:
    return key in ("five_hour", "seven_day")


def windows_from_info(info: dict) -> list[dict]:
    """Quota windows in `rate_limit_info.unifiedWindows` (`five_hour` -> 5h, `seven_day` -> weekly).

    `utilization` is a 0-1 fraction (clamped to [0, 1]); remaining = 1 - utilization, and a
    `rejected` window has remaining 0. A window with neither is skipped. The exact `five_hour` /
    `seven_day` key wins; model-specific `seven_day_*` keys count only when it is missing.
    """
    unified = info.get("unifiedWindows")
    out: list[dict] = []
    if not isinstance(unified, dict):
        return out
    exact = {k for k in unified if _is_exact_key(k) and isinstance(unified[k], dict)}
    for key, item in unified.items():
        if not _is_exact_key(key) and window_for(key) in {window_for(k) for k in exact}:
            continue
        window = window_for(key)
        if window is None or not isinstance(item, dict):
            continue
        util = item.get("utilization")
        status = item.get("status") if isinstance(item.get("status"), str) else None
        if isinstance(util, (int, float)) and not isinstance(util, bool):
            remaining = 1.0 - max(0.0, min(1.0, float(util)))
        elif status == "rejected":
            remaining = 0.0
        else:
            continue
        out.append({"window": window, "remaining_fraction": remaining,
                    "reset_at": to_iso_utc(item.get("resetsAt", item.get("resets_at"))), "status": status,
                    "key": key})
    return out


def to_iso_utc(value: Any) -> str | None:
    """Convert epoch seconds (or milliseconds), numeric strings or ISO-8601 text to ISO UTC."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        try:
            value = float(text)
        except ValueError:
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, (int, float)):
        seconds = value / 1000.0 if value > 1e11 else float(value)
        try:
            return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (OverflowError, OSError, ValueError):
            return None
    return None


def rate_limit_info(event: dict) -> dict | None:
    """Return the rate-limit info dict carried by a stream/transcript event, if any."""
    candidates = [
        event.get("rate_limit_info"),
        event.get("rateLimitInfo"),
        event.get("quotaLimits"),
        (event.get("apiErrorParams") or {}).get("rate_limit_info") if isinstance(event.get("apiErrorParams"), dict) else None,
    ]
    for item in candidates:
        if isinstance(item, dict):
            return item
    if "resetsAt" in event and "rateLimitType" in event:
        return event
    return None


def _denials(result_event: dict | None) -> tuple[dict, ...]:
    """Structural view of `permission_denials`: the tool, plus a command prefix (first word of a
    shell command) or a path class (relative, home or absolute); never the command text or path."""
    raw = (result_event or {}).get("permission_denials")
    out = []
    for item in raw if isinstance(raw, list) else ():
        if not (isinstance(item, dict) and isinstance(item.get("tool_name"), str)):
            continue
        d: dict[str, Any] = {"tool": item["tool_name"], "source": "policy"}
        tin = item.get("tool_input") if isinstance(item.get("tool_input"), dict) else {}
        cmd = tin.get("command")
        if isinstance(cmd, str) and cmd.split():
            d["command_prefix"] = cmd.split()[0][:40]
        path = tin.get("file_path") or tin.get("path")
        if isinstance(path, str) and path:
            d["path_class"] = "home" if path.startswith("~") else "absolute" if path.startswith("/") else "relative"
        out.append(d)
    return tuple(out)


def parse_stream(lines: Iterable[str], exit_code: int = 0) -> RunnerResult:
    """Parse Claude Code `--output-format stream-json` lines into a RunnerResult."""
    result_event = None
    session_id = None
    tool_calls: list[str] = []
    rejected: dict | None = None
    windows: list[dict] = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if isinstance(event.get("session_id"), str) and event["session_id"]:
            session_id = event["session_id"]
        info = rate_limit_info(event)
        if info is not None:
            found = windows_from_info(info)
            if found:
                windows = found  # the newest event wins
            blocked = next((w for w, i in (info.get("unifiedWindows") or {}).items()
                            if isinstance(i, dict) and i.get("status") == "rejected"), None) \
                if isinstance(info.get("unifiedWindows"), dict) else None
            if info.get("status") == "rejected":
                rejected = info
            elif blocked:
                rejected = {**info["unifiedWindows"][blocked], "rateLimitType": blocked}
        if event.get("type") == "assistant":
            content = (event.get("message") or {}).get("content")
            for item in content if isinstance(content, list) else ():
                if isinstance(item, dict) and item.get("type") == "tool_use":
                    name = item.get("name")
                    if isinstance(name, str):
                        tool_calls.append(name)
        elif event.get("type") == "result":
            result_event = event
    denials = _denials(result_event)
    quota_fields: dict[str, Any] = {}
    if rejected is not None and (result_event is None or result_event.get("is_error") or exit_code):
        quota_fields = {
            "status": "quota",
            "resume_after": to_iso_utc(rejected.get("resetsAt", rejected.get("resets_at"))),
            "quota_window": window_for(rejected.get("rateLimitType")),
        }
    if result_event is None:
        return RunnerResult(
            text="",
            session_id=session_id,
            exit_code=exit_code,
            is_error=True,
            tool_calls=tuple(tool_calls),
            error_message="no result event in stream",
            quota_windows=tuple(windows),
            **({"status": "failed"} | quota_fields),
        )
    is_error = bool(exit_code) or bool(result_event.get("is_error"))
    text = str(result_event.get("result") or "")
    cost = result_event.get("total_cost_usd")
    usage = result_event.get("usage") if isinstance(result_event.get("usage"), dict) else {}
    return RunnerResult(
        text=text,
        session_id=result_event.get("session_id") or session_id,
        exit_code=exit_code,
        is_error=is_error,
        cost_usd=float(cost) if isinstance(cost, (int, float)) else None,
        usage=usage,
        tool_calls=tuple(tool_calls),
        error_message=text if is_error else "",
        quota_windows=tuple(windows),
        denials=denials,
        **({"status": "failed" if is_error else "done"} | quota_fields),
    )
