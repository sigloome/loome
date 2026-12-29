"""Antigravity CLI headless runner (`agy -p`) implementing core/runner.

Uses `--output-format json` (one result object with `conversation_id`, `status`,
`response`, `usage`) rather than `stream-json`: loome only needs the final result,
and a single object is simpler and safer to parse.

`agy` must run outside the macOS sandbox: it binds localhost and writes
`~/.gemini/antigravity-cli/log`.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from core.runner.port import Preflight, RunnerRequest, RunnerResult, UnsupportedRequest

# Structural quota signals: exact status / error-code enum values or HTTP-style
# numeric codes, never free text.
QUOTA_CODES = frozenset({
    "RESOURCE_EXHAUSTED", "QUOTA_EXHAUSTED", "QUOTA_EXCEEDED", "RATE_LIMIT_EXCEEDED",
    "TOO_MANY_REQUESTS", "429",
})
QUOTA_NUMERIC = frozenset({429})
NO_WINDOW_TIME = "1970-01-01T00:00:00Z"
_GO_DURATION_RE = re.compile(r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m(?!s))?(?:(\d+(?:\.\d+)?)s)?(?:(\d+(?:\.\d+)?)ms)?")
_TRANSPORT_RE = re.compile(
    r"tls handshake (?:eof|timeout)|stream disconnected before completion|"
    r"the connection to the agent was interrupted before the response finished|"
    r"conversation update stream lost|connection reset by peer|"
    r"unexpected eof|socket hang up|\b(?:get|post|put|delete|head)\s+\"[a-z][a-z0-9+.-]*://[^\"\n]+\":\s*eof\b|"
    r"\b(?:econnreset|etimedout|econnrefused|epipe|enetunreach|eai_again)\b",
    re.IGNORECASE,
)
_INVALID_MODEL_RE = re.compile(
    r"(?:^|\berror:\s*)invalid model selection\s*\([^)\n]*\):\s*(.+)",
    re.IGNORECASE | re.DOTALL | re.MULTILINE,
)
_WINDOW_ALIASES = {
    "5h": "5h",
    "five_hour": "5h",
    "weekly": "weekly",
    "seven_day": "weekly",
    "7d": "weekly",
}
_WINDOW_BY_MINUTES = {300: "5h", 10080: "weekly"}
# Engine-level deny rules enforced by `agy --settings` in read-only mode (verified on agy 1.6.1).
# `command(regex:.*)` and `command(*)` both hard-block shell commands even when user settings.json
# has `permissions.allow` entries (non-`read_file` allow rules are also stripped).
READ_ONLY_DENY_RULES = ("command(regex:.*)", "command(*)", "write_file(*)", "mcp(*)", "read_url(*)")
# Sensitive paths under `$HOME` blocked via resolved absolute `read_file(<abs-path>)` prefix rules
# (verified on agy 1.6.1: `read_file(...)` matches resolved absolute path prefixes, not `~` or globs).
_READ_ONLY_SENSITIVE_HOME_PATHS = (
    ".loome/secrets.env",
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".config/gcloud",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
)
_SERVICE_CODES = {
    "UNAVAILABLE": "service_unavailable",
    "503": "service_unavailable",
    "BILLING_ERROR": "billing_error",
    "BILLING_HARD_LIMIT_REACHED": "billing_hard_limit_reached",
    "MODEL_NOT_FOUND": "model_not_found",
    "UNSUPPORTED_MODEL": "unsupported_model",
    "UNAUTHENTICATED": "logged_out",
    "PERMISSION_DENIED": "auth_error",
    "DEADLINE_EXCEEDED": "transient_network",
    "ECONNRESET": "transient_network",
    "ETIMEDOUT": "transient_network",
    "ECONNREFUSED": "transient_network",
}


def _resolve_configured_bin(configured: str) -> Path | None:
    """Resolve `LOOME_AGY_BIN`: bare binary names look up PATH; paths expand `~`."""
    if os.sep not in configured and (os.altsep is None or os.altsep not in configured):
        found = shutil.which(configured)
        return Path(found).expanduser() if found else None
    return Path(configured).expanduser()


_FORBIDDEN_ALLOW_CHARS = frozenset("*?[]()")


def _has_forbidden_allow_char(text: str) -> bool:
    return any(ch in _FORBIDDEN_ALLOW_CHARS or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _user_permissions() -> dict[str, list[str]]:
    """Read `permissions.allow` and `permissions.deny` from `~/.gemini/antigravity-cli/settings.json`.

    Verified on agy 1.6.1: `--settings` replaces `permissions.allow` and `permissions.deny`
    per sub-key instead of merging them, so read-only runs carry forward user deny rules and
    (when not restricted) safe `read_file(<abs-path>)` allow rules.
    """
    path = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"allow": [], "deny": []}
    if not isinstance(data, dict):
        return {"allow": [], "deny": []}
    perms = data.get("permissions")
    if not isinstance(perms, dict):
        return {"allow": [], "deny": []}
    out: dict[str, list[str]] = {}
    for key in ("allow", "deny"):
        raw = perms.get(key)
        out[key] = [r for r in raw if isinstance(r, str) and r.strip()] if isinstance(raw, list) else []
    return out


def _sensitive_home_targets(raw_home: Path, resolved_home: Path) -> list[Path]:
    """Deduplicated raw and symlink-resolved Paths for sensitive locations under `$HOME`."""
    targets: list[Path] = []
    for rel in _READ_ONLY_SENSITIVE_HOME_PATHS:
        candidates = [raw_home / rel, resolved_home / rel]
        for base in (raw_home, resolved_home):
            try:
                candidates.append((base / rel).resolve())
            except (OSError, RuntimeError):
                pass
        for cand in candidates:
            if cand not in targets:
                targets.append(cand)
    return targets


def _resolve_read_file_rule_path(rule: str) -> Path | None:
    """Parse an absolute `read_file(<abs-path>)` rule and return its resolved Path, or None."""
    text = rule.strip()
    if not (text.startswith("read_file(") and text.endswith(")")):
        return None
    raw_path = text[len("read_file("):-1].strip()
    if not raw_path or raw_path.startswith("regex:") or _has_forbidden_allow_char(raw_path):
        return None
    path = Path(raw_path)
    if not path.is_absolute():
        return None
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if _has_forbidden_allow_char(str(resolved)):
        return None
    return resolved


def _safe_read_only_allow_rule(
    rule: str,
    raw_home: Path,
    resolved_home: Path,
    denied_targets: tuple[Path, ...] | list[Path] = (),
) -> str | None:
    """Return a normalized `read_file(<resolved-abs-path>)` allow rule, or None if unsafe.

    Rejects non-`read_file(...)` rules, wildcards/regex, delimiter/control chars (`(`, `)`, ASCII
    control chars `< 0x20` / `0x7f`) on both raw and resolved paths, relative paths (including
    `~`), `/`, `$HOME`, ancestors of `$HOME`, and any denied/sensitive paths (or their
    descendants) so read-only runs only read explicitly allowed non-denied subtrees.
    """
    resolved = _resolve_read_file_rule_path(rule)
    if resolved is None:
        return None
    if resolved == Path("/") or resolved == resolved_home or resolved == raw_home:
        return None
    if resolved in resolved_home.parents or resolved in raw_home.parents:
        return None
    for target in denied_targets:
        if resolved == target or target in resolved.parents:
            return None
    return f"read_file({resolved})"


def _safe_read_only_dir(
    directory: Path,
    raw_home: Path,
    resolved_home: Path,
    denied_targets: tuple[Path, ...] | list[Path],
) -> Path | None:
    """Validate an extra read-only directory (must be an existing non-symlink dir not overlapping denied/sensitive targets)."""
    if not isinstance(directory, Path):
        directory = Path(directory)
    if not directory.is_absolute() or directory.is_symlink() or not directory.is_dir():
        return None
    safe = _safe_read_only_allow_rule(f"read_file({directory})", raw_home, resolved_home, denied_targets)
    if safe is None:
        return None
    resolved = Path(safe[len("read_file("):-1])
    for target in denied_targets:
        if resolved == target or target in resolved.parents or resolved in target.parents:
            return None
    return resolved


def _read_only_sensitive_deny_rules(sensitive_targets: list[Path] | None = None) -> list[str]:
    """Absolute `read_file(...)` prefix deny rules for sensitive paths under `$HOME`.

    Writes both the raw `$HOME/<rel>` path, `$HOME.resolve()/<rel>`, and `(home / rel).resolve()`
    (deduplicated) so symlinks on `$HOME` or on the sensitive target itself cannot bypass `deny`.
    """
    if sensitive_targets is None:
        raw_home = Path.home()
        sensitive_targets = _sensitive_home_targets(raw_home, raw_home.resolve())
    return [f"read_file({cand})" for cand in sensitive_targets]


class AgyRunner:
    """Builds `agy -p` commands and parses `--output-format json` output."""

    host = "antigravity"
    supports_read_only = True
    # Read-only inspection tools enforced by `agy --mode plan` + engine-level `permissions.deny`.
    read_only_tools = ("read_file", "grep_search", "find_by_name", "list_dir")
    # Strip ACP-injected isolation env vars from inherited process env before spawning `agy`.
    # Keep AGY_CLI_FORCE_FILE_TOKEN_STORAGE scrubbed: setting it breaks agy 1.6.5 unified-session
    # slot discovery. Callers spawning `agy` must also pass a closed pipe on stdin (not /dev/null,
    # which agy's ModeCharDevice check mistakes for a TTY) and start_new_session=True (to detach
    # /dev/tty) so agy's headless guard skips interactive browser OAuth.
    scrub_env = (
        "AGY_CLI_FORCE_FILE_TOKEN_STORAGE",
        "AGY_ACP_FORCE_FILE_TOKEN_STORAGE",
        "ANTIGRAVITY_APP_DATA_DIR",
        "GEMINI_HOME",
        "GEMINI_DIR",
    )

    @staticmethod
    def binary() -> str:
        """Absolute path of the host binary: $LOOME_AGY_BIN, else the one on PATH."""
        return os.environ.get("LOOME_AGY_BIN") or shutil.which("agy") or "agy"

    def job_env(self) -> dict[str, str]:
        """Environment an unattended job needs to find this host (resolved at print time)."""
        configured = os.environ.get("LOOME_AGY_BIN")
        if configured:
            resolved = _resolve_configured_bin(configured)
            return {"LOOME_AGY_BIN": str(resolved.resolve())} if resolved else {}
        found = shutil.which("agy")
        return {"LOOME_AGY_BIN": str(Path(found).expanduser().resolve())} if found else {}

    def preflight(self, request: RunnerRequest) -> Preflight:
        """Cheap, read-only availability check: verify `agy` exists and is executable.

        Does not invoke `agy` (which binds localhost and writes log files) or read credentials.
        """
        configured = os.environ.get("LOOME_AGY_BIN")
        if configured:
            path = _resolve_configured_bin(configured)
            if path is None or not (path.is_file() and os.access(path, os.X_OK)):
                return Preflight(False, "config", "binary_missing")
            return Preflight()
        if not shutil.which("agy"):
            return Preflight(False, "config", "binary_missing")
        return Preflight()

    def build_argv(self, request: RunnerRequest, binary: Path | str | None = None) -> list[str]:
        read_only = request.write_access is False
        if read_only and request.slash_command:
            raise UnsupportedRequest("cannot run slash_command in read-only mode")
        if request.allowed_tools:
            raise UnsupportedRequest("cannot enforce allowed_tools")
        if request.tools and not (read_only and set(request.tools) == set(self.read_only_tools)):
            raise UnsupportedRequest("cannot enforce an arbitrary tool list")
        exe = str(binary) if binary is not None else self.binary()
        prompt = request.prompt
        if request.slash_command:
            prompt = f"{request.slash_command} {prompt}".strip()
        if request.system_prompt:
            prompt = f"{request.system_prompt}\n\n{prompt}"
        # `-p` takes the prompt as its own value; the `=` form keeps a prompt that starts with
        # `-` from being read as a flag. A bare trailing prompt is ignored by agy 1.5.26.
        argv = [exe, f"-p={prompt}", "--output-format", "json"]
        model = request.model.strip()
        if model:
            # agy 1.6.x expects the full `<model>-<effort>` ID on `--model` without `--effort`.
            argv.extend(["--model", model])
        if request.resume_session_id:
            argv.extend(["--conversation", request.resume_session_id])
        settings = dict(request.settings or {})
        raw_home = Path.home()
        resolved_home = raw_home.resolve()
        sensitive_targets = _sensitive_home_targets(raw_home, resolved_home)
        user_perms = _user_permissions()
        perms_in = dict(settings["permissions"]) if isinstance(settings.get("permissions"), dict) else {}
        raw_deny = perms_in.get("deny")
        req_deny = [r for r in raw_deny if isinstance(r, str)] if isinstance(raw_deny, list) else []
        deny: list[str] = []
        denied_targets: list[Path] = list(sensitive_targets)
        for rule in (*req_deny, *user_perms["deny"]):
            if rule not in deny:
                deny.append(rule)
            resolved_deny = _resolve_read_file_rule_path(rule)
            if resolved_deny is not None:
                if resolved_deny not in denied_targets:
                    denied_targets.append(resolved_deny)
                resolved_rule = f"read_file({resolved_deny})"
                if resolved_rule not in deny:
                    deny.append(resolved_rule)
        validated_ro_dirs: list[Path] = []
        for ro_dir in request.read_only_dirs:
            safe_dir = _safe_read_only_dir(ro_dir, raw_home, resolved_home, denied_targets)
            if safe_dir is not None and safe_dir not in validated_ro_dirs:
                validated_ro_dirs.append(safe_dir)

        seen_dirs: set[str] = set()
        for directory in (*request.add_dirs, *validated_ro_dirs):
            d_str = str(directory)
            if d_str not in seen_dirs:
                seen_dirs.add(d_str)
                argv.extend(["--add-dir", d_str])
        explicit_sandbox = settings.get("enableTerminalSandbox") is True
        if read_only:
            # `--disable-slash-commands` neutralizes `--mode plan` in agy 1.6.1; omit it here and
            # enforce hard read-only at the engine permission layer via `permissions.allow`
            # (empty when `restricted` with no `read_only_dirs`; validated `read_only_dirs`
            # append only `read_file(<safe_dir>)`) and `permissions.deny`.
            argv.extend(["--mode", "plan"])
            settings["toolPermission"] = "request-review"
            settings["agentMode"] = "plan"
            perms = dict(perms_in)
            for rule in (*READ_ONLY_DENY_RULES, *_read_only_sensitive_deny_rules(sensitive_targets)):
                if rule not in deny:
                    deny.append(rule)
            perms["deny"] = deny
            allow: list[str] = []
            if not request.restricted:
                raw_allow = perms.get("allow")
                req_allow = [r for r in raw_allow if isinstance(r, str)] if isinstance(raw_allow, list) else []
                for rule in (*req_allow, *user_perms["allow"]):
                    safe = _safe_read_only_allow_rule(rule, raw_home, resolved_home, denied_targets)
                    if safe and safe not in allow:
                        allow.append(safe)
            for safe_dir in validated_ro_dirs:
                rule = f"read_file({safe_dir})"
                if rule not in allow:
                    allow.append(rule)
            perms["allow"] = allow
            settings["permissions"] = perms
        else:
            if validated_ro_dirs:
                perms = dict(perms_in)
                ro_deny = list(deny)
                for safe_dir in validated_ro_dirs:
                    rule = f"write_file({safe_dir})"
                    if rule not in ro_deny:
                        ro_deny.append(rule)
                perms["deny"] = ro_deny
                settings["permissions"] = perms
            if request.disable_slash_commands and not request.slash_command:
                argv.append("--disable-slash-commands")
            if request.sandbox:
                # D-be9db1ee: do not enable agy `--sandbox` / `enableTerminalSandbox` by default;
                # still enforce `request-review` so permissive host settings cannot leak in.
                settings["toolPermission"] = "request-review"
        if explicit_sandbox:
            argv.append("--sandbox")
        if settings:
            argv.extend(["--settings", json.dumps(settings)])
        # A Go duration: a bare number is rejected ("missing unit in duration").
        argv.extend(["--print-timeout", f"{int(request.timeout)}s"])
        return argv

    def build_resume_argv(
        self, session_id: str, prompt: str, request: RunnerRequest, binary: Path | str | None = None
    ) -> list[str]:
        from dataclasses import replace

        return self.build_argv(replace(request, prompt=prompt, resume_session_id=session_id), binary)

    def parse_output(self, stdout: str, exit_code: int = 0) -> RunnerResult:
        return parse_json(stdout, exit_code=exit_code)

    def parse_error_stream(self, stderr: str) -> str:
        """Classify structured CLI startup or transport errors on stderr."""
        return _cli_error_code(stderr)


def _parse_ts(value: Any) -> str | None:
    if isinstance(value, bool) or value is None or value == NO_WINDOW_TIME:
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            return None
        secs = value / 1000.0 if value > 1e11 else float(value)
        try:
            return datetime.fromtimestamp(secs, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return _parse_ts(float(text))
        except ValueError:
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return None


def _parse_duration_seconds(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        secs = float(value)
        return secs if math.isfinite(secs) and secs >= 0 else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        val = float(text)
        return val if math.isfinite(val) and val >= 0 else None
    except ValueError:
        pass
    m = _GO_DURATION_RE.fullmatch(text)
    if not m or not any(m.groups()):
        return None
    h, mins, s, ms = (float(g) if g else 0.0 for g in m.groups())
    total = h * 3600.0 + mins * 60.0 + s + ms / 1000.0
    return total if math.isfinite(total) and total >= 0 else None


def _error_sources(obj: dict[str, Any], err: Any) -> list[dict[str, Any]]:
    """Collect structured error dicts (top-level, nested `error`, gRPC `details`/`metadata`, embedded JSON)."""
    sources: list[dict[str, Any]] = []
    seen: set[int] = set()
    stack: list[Any] = [obj]
    if err is not None:
        stack.append(err)
    while stack:
        cur = stack.pop()
        if isinstance(cur, str) and cur.lstrip().startswith("{"):
            try:
                parsed = json.loads(cur)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                stack.append(parsed)
            continue
        if not isinstance(cur, dict) or id(cur) in seen:
            continue
        seen.add(id(cur))
        sources.append(cur)
        nested = cur.get("error")
        if nested is not None and nested is not cur:
            stack.append(nested)
        details = cur.get("details")
        if isinstance(details, list):
            for d in details:
                if isinstance(d, dict):
                    stack.append(d)
        metadata = cur.get("metadata")
        if isinstance(metadata, dict):
            stack.append(metadata)
        msg = cur.get("message")
        if isinstance(msg, str) and msg.lstrip().startswith("{"):
            stack.append(msg)
    return sources


def _reset_iso(sources: list[dict[str, Any]], now: datetime | None = None) -> str | None:
    for src in sources:
        for key in ("reset_time", "resets_at", "reset_at", "resetsAt", "resetTime", "quotaResetTimeStamp"):
            iso = _parse_ts(src.get(key))
            if iso is not None:
                return iso
    base = now or datetime.now(timezone.utc)
    for src in sources:
        for key in ("retry_after", "retry_delay", "retryDelay", "resets_in_seconds", "resetsInSeconds",
                    "quotaResetDelay", "quota_reset_delay", "retry_after_seconds"):
            secs = _parse_duration_seconds(src.get(key))
            if secs is not None and math.isfinite(secs):
                try:
                    return (base + timedelta(seconds=secs)).strftime("%Y-%m-%dT%H:%M:%SZ")
                except (OverflowError, ValueError):
                    return None
    return None


def _quota_window(sources: list[dict[str, Any]]) -> str | None:
    for src in sources:
        for key in ("quota_window", "quotaWindow", "window", "rate_limit_type", "rateLimitType"):
            val = src.get(key)
            if isinstance(val, str):
                low = val.strip().lower()
                if low in _WINDOW_ALIASES:
                    return _WINDOW_ALIASES[low]
                if low.startswith("seven_day_"):
                    return "weekly"
        minutes = src.get("window_minutes")
        if (isinstance(minutes, (int, float)) and not isinstance(minutes, bool)
                and math.isfinite(minutes) and minutes == int(minutes)):
            mapped = _WINDOW_BY_MINUTES.get(int(minutes))
            if mapped is not None:
                return mapped
    return None


def _is_quota(sources: list[dict[str, Any]]) -> bool:
    for src in sources:
        for key in ("status", "code", "error_code", "reason", "type", "status_code", "http_status", "httpStatus"):
            val = src.get(key)
            if isinstance(val, str) and val.strip().upper() in QUOTA_CODES:
                return True
            if isinstance(val, int) and not isinstance(val, bool) and val in QUOTA_NUMERIC:
                return True
    return False


def _service_code(sources: list[dict[str, Any]]) -> str:
    for src in sources:
        for key in ("status", "code", "error_code", "reason", "type", "status_code", "http_status", "httpStatus"):
            val = src.get(key)
            if isinstance(val, bool) or not isinstance(val, (str, int)):
                continue
            mapped = _SERVICE_CODES.get(str(val).strip().upper(), "")
            if mapped:
                return mapped
    return ""


def _cli_error_code(text: Any) -> str:
    """Classify structured CLI startup/transport errors from agy JSON `error` or stderr."""
    if not isinstance(text, str) or not text:
        return ""
    match = _INVALID_MODEL_RE.search(text)
    if match:
        detail = match.group(1).lower()
        if "--effort is not supported for model" in detail:
            return "unsupported_model"
        if "is not recognized as a known model or custom model in settings" in detail:
            # When agy's startup FetchAvailableModels fails (e.g. loadCodeAssist EOF), agy prints no
            # "Available models:" section; a populated catalog lists the available display names.
            return "model_not_found" if "available models:" in detail else "transient_network"
    if _TRANSPORT_RE.search(text):
        return "transient_network"
    return ""


def _session_id(obj: dict[str, Any]) -> str | None:
    for key in ("conversation_id", "conversationId", "session_id"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def parse_json(stdout: str, exit_code: int = 0) -> RunnerResult:
    """Parse the `agy -p --output-format json` result object into a RunnerResult."""
    obj: Any = None
    try:
        obj = json.loads(stdout)
    except ValueError:
        # Tolerate leading log noise: take the last line that parses as an object.
        for line in reversed(stdout.splitlines()):
            try:
                cand = json.loads(line)
            except ValueError:
                continue
            if isinstance(cand, dict):
                obj = cand
                break
    if not isinstance(obj, dict):
        return RunnerResult(
            text="", exit_code=exit_code, is_error=True, status="failed",
            error_message="agy produced no parseable JSON result",
        )
    session_id = _session_id(obj)
    text = obj.get("response") if isinstance(obj.get("response"), str) else ""
    usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
    status_field = obj.get("status")
    ok = status_field == "SUCCESS" and not exit_code
    err = obj.get("error")
    err_msg = ""
    if isinstance(err, dict):
        err_msg = str(err.get("message") or "")
    elif isinstance(err, str):
        err_msg = err
    if not ok and not err_msg:
        err_msg = str(obj.get("message") or f"agy status {status_field}")
    sources = _error_sources(obj, err) if not ok else []
    if not ok and _is_quota(sources):
        return RunnerResult(
            text=text, session_id=session_id, exit_code=exit_code, is_error=True, usage=usage,
            error_message=err_msg, status="quota",
            resume_after=_reset_iso(sources),
            quota_window=_quota_window(sources),
        )
    mapped = "" if ok else _service_code(sources)
    if not ok and not mapped:
        mapped = _cli_error_code(err_msg)
    return RunnerResult(
        text=text, session_id=session_id, exit_code=exit_code, is_error=not ok, usage=usage,
        error_code=mapped,
        error_message="" if ok else err_msg, status="done" if ok else "failed",
    )
