"""Antigravity CLI headless runner (`agy -p`) implementing core/runner.

Uses `--output-format json` (one result object with `conversation_id`, `status`,
`response`, `usage`) rather than `stream-json`: loome only needs the final result,
and a single object is simpler and safer to parse.

`agy` must run outside the macOS sandbox: it binds localhost and writes
`~/.gemini/antigravity-cli/log`.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from core.runner.port import RunnerRequest, RunnerResult, UnsupportedRequest

# Structural quota signals: exact status / error-code enum values or HTTP-style
# numeric codes, never free text.
QUOTA_CODES = frozenset({
    "RESOURCE_EXHAUSTED", "QUOTA_EXHAUSTED", "QUOTA_EXCEEDED", "RATE_LIMIT_EXCEEDED", "TOO_MANY_REQUESTS",
})
QUOTA_NUMERIC = frozenset({429})
NO_WINDOW_TIME = "1970-01-01T00:00:00Z"
_GO_DURATION_RE = re.compile(r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m(?!s))?(?:(\d+(?:\.\d+)?)s)?(?:(\d+(?:\.\d+)?)ms)?")
_TRANSPORT_RE = re.compile(
    r"tls handshake eof|stream disconnected before completion|connection reset by peer|"
    r"unexpected eof|socket hang up|\b(?:econnreset|etimedout|econnrefused|epipe|enetunreach|eai_again)\b",
    re.IGNORECASE,
)
_SERVICE_CODES = {
    "UNAVAILABLE": "service_unavailable",
    "503": "service_unavailable",
    "BILLING_ERROR": "billing_error",
    "MODEL_NOT_FOUND": "model_not_found",
    "UNSUPPORTED_MODEL": "unsupported_model",
    "UNAUTHENTICATED": "logged_out",
    "PERMISSION_DENIED": "auth_error",
    "DEADLINE_EXCEEDED": "transient_network",
    "ECONNRESET": "transient_network",
    "ETIMEDOUT": "transient_network",
    "ECONNREFUSED": "transient_network",
}


class AgyRunner:
    """Builds `agy -p` commands and parses `--output-format json` output."""

    host = "antigravity"

    def build_argv(self, request: RunnerRequest, binary: Path | str | None = None) -> list[str]:
        # Terminal confinement cannot enforce read-only file tools or an explicit tool list.
        if request.write_access is False or request.tools or request.allowed_tools:
            raise UnsupportedRequest("cannot enforce read-only access or a tool list")
        exe = str(binary) if binary is not None else "agy"
        prompt = request.prompt
        if request.slash_command:
            prompt = f"{request.slash_command} {prompt}".strip()
        if request.system_prompt:
            prompt = f"{request.system_prompt}\n\n{prompt}"
        # `-p` takes the prompt as its own value; the `=` form keeps a prompt that starts with
        # `-` from being read as a flag. A bare trailing prompt is ignored by agy 1.5.26.
        argv = [exe, f"-p={prompt}", "--output-format", "json"]
        if request.model:
            argv.extend(["--model", request.model])
        if request.resume_session_id:
            argv.extend(["--conversation", request.resume_session_id])
        for directory in request.add_dirs:
            argv.extend(["--add-dir", str(directory)])
        settings = dict(request.settings or {})
        if request.sandbox:
            argv.append("--sandbox")
            settings.update(enableTerminalSandbox=True, toolPermission="request-review")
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
        """Classify structured or CLI-stream transport errors on stderr."""
        return "transient_network" if isinstance(stderr, str) and _TRANSPORT_RE.search(stderr) else ""


def _parse_ts(value: Any) -> str | None:
    if isinstance(value, bool) or value is None or value == NO_WINDOW_TIME:
        return None
    if isinstance(value, (int, float)):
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
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
        return float(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        val = float(text)
        return val if val >= 0 else None
    except ValueError:
        pass
    m = _GO_DURATION_RE.fullmatch(text)
    if not m or not any(m.groups()):
        return None
    h, mins, s, ms = (float(g) if g else 0.0 for g in m.groups())
    return h * 3600.0 + mins * 60.0 + s + ms / 1000.0


def _reset_iso(obj: dict[str, Any], err: Any, now: datetime | None = None) -> str | None:
    sources: list[dict[str, Any]] = [obj]
    if isinstance(err, dict):
        sources.append(err)
        details = err.get("details")
        if isinstance(details, list):
            for d in details:
                if isinstance(d, dict):
                    sources.append(d)
                    if isinstance(d.get("metadata"), dict):
                        sources.append(d["metadata"])
    for src in sources:
        for key in ("reset_time", "resets_at", "reset_at", "resetsAt", "resetTime", "quotaResetTimeStamp"):
            iso = _parse_ts(src.get(key))
            if iso is not None:
                return iso
    base = now or datetime.now(timezone.utc)
    for src in sources:
        for key in ("retry_after", "retry_delay", "retryDelay", "resets_in_seconds", "quotaResetDelay"):
            secs = _parse_duration_seconds(src.get(key))
            if secs is not None:
                return (base + timedelta(seconds=secs)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return None


def _is_quota(obj: dict[str, Any]) -> bool:
    candidates: list[Any] = [obj.get("status"), obj.get("code"), obj.get("error_code")]
    err = obj.get("error")
    if isinstance(err, dict):
        candidates.extend([err.get("code"), err.get("status")])
    return any(
        (isinstance(c, str) and c.upper() in QUOTA_CODES) or (isinstance(c, int) and c in QUOTA_NUMERIC)
        for c in candidates
    )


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
    session_id = obj.get("conversation_id") if isinstance(obj.get("conversation_id"), str) else None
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
    if not ok and _is_quota(obj):
        return RunnerResult(
            text=text, session_id=session_id, exit_code=exit_code, is_error=True, usage=usage,
            error_message=err_msg, status="quota",
            resume_after=_reset_iso(obj, err),
        )
    code = obj.get("error_code") or obj.get("code")
    if isinstance(err, dict):
        code = err.get("status") or err.get("code") or code
    mapped = "" if ok else _SERVICE_CODES.get(str(code or status_field).upper(), "")
    if not ok and not mapped and _TRANSPORT_RE.search(err_msg):
        mapped = "transient_network"
    return RunnerResult(
        text=text, session_id=session_id, exit_code=exit_code, is_error=not ok, usage=usage,
        error_code=mapped,
        error_message="" if ok else err_msg, status="done" if ok else "failed",
    )
