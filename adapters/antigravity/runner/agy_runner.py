"""Antigravity CLI headless runner (`agy -p`) implementing core/runner.

Uses `--output-format json` (one result object with `conversation_id`, `status`,
`response`, `usage`) rather than `stream-json`: loome only needs the final result,
and a single object is simpler and safer to parse.

`agy` must run outside the macOS sandbox: it binds localhost and writes
`~/.gemini/antigravity-cli/log`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from core.runner.port import RunnerRequest, RunnerResult, UnsupportedRequest

# Structural quota signals: exact status / error-code enum values or HTTP-style
# numeric codes, never free text. NOTE: not yet observed from a real exhausted
# `agy` run (gap); if agy reports another code the run stays `failed`.
QUOTA_CODES = frozenset({"RESOURCE_EXHAUSTED", "QUOTA_EXHAUSTED", "QUOTA_EXCEEDED"})
QUOTA_NUMERIC = frozenset({429})
NO_WINDOW_TIME = "1970-01-01T00:00:00Z"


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
        reset = obj.get("reset_time") or (err.get("reset_time") if isinstance(err, dict) else None)
        if reset == NO_WINDOW_TIME:
            reset = None
        return RunnerResult(
            text=text, session_id=session_id, exit_code=exit_code, is_error=True, usage=usage,
            error_message=err_msg, status="quota",
            resume_after=reset if isinstance(reset, str) else None,
        )
    code = obj.get("error_code") or obj.get("code")
    if isinstance(err, dict):
        code = err.get("status") or err.get("code") or code
    service_codes = {"UNAVAILABLE": "service_unavailable", "503": "service_unavailable",
                     "BILLING_ERROR": "billing_error"}
    return RunnerResult(
        text=text, session_id=session_id, exit_code=exit_code, is_error=not ok, usage=usage,
        error_code="" if ok else service_codes.get(str(code or status_field).upper(), ""),
        error_message="" if ok else err_msg, status="done" if ok else "failed",
    )
