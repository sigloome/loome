"""Claude Code headless runner (`claude -p`) implementing core/runner."""

from __future__ import annotations

import json
import os
import posixpath
import re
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


# -- structural kind of a denied request -------------------------------------------------------
#
# `kind` says what a denial is about, from the shape of the request only (never stored as text):
#   push, credential, network, outside-path: a gated effect (the owner is told, the run never routes around it);
#   heredoc, multi: only a shell-shape problem, and only when the command is PROVEN to be nothing else;
#   unknown: anything else. When in doubt the kind is unknown, never a shape kind.
# A request that is both a shape problem and a gated effect gets the gated kind. The shape kinds are
# an allowlist: a command is `multi` only when every segment is a known local command with checked
# arguments, and `heredoc` only for `python3 -` or `cat > <file>` with a body that imports nothing
# but a few pure modules and touches no process, environment or deletion API.

GATED_KINDS = ("push", "credential", "network", "outside-path")
SHAPE_KINDS = ("heredoc", "multi")

_PUSH = re.compile(r"\bgit\b[^;&|\n]*\b(push|send-pack)\b")
_CREDENTIAL = re.compile(
    r"\.ssh|\.aws|\.gnupg|\.netrc|\.npmrc|\.pypirc|\.kube|\.docker/config|\.env|secret|cred|token|"
    r"passw(or)?d|api[_-]?key|private[_-]?key|\.pem\b|id_(rsa|ed25519)|keychain", re.IGNORECASE)
_NETWORK = re.compile(
    r"://|\w@[\w.-]+:|(?<![\w./-])(curl|wget|nc|ncat|telnet|ssh|scp|sftp|rsync|ftp|npx|gh|glab|docker|podman|"
    r"kubectl|terraform|helm|aws|gcloud|vercel|mail|sendmail|dig|nslookup|ping|openssl)(?![\w-])"
    r"|\bgit\b[^;&|\n]*\b(clone|pull|ls-remote)\b|\bgo\s+(get|install)\b"
    r"|\b(npm|yarn|pnpm|pip3?|uv|cargo|gem|brew|apt|apt-get|poetry|bundle|conda)\b[^;&|\n]*"
    r"\b(install|add|ci|update|upgrade|fetch|publish|download|sync|deploy|dlx|i)\b"
    r"|\b(urllib|socket|http\.client|httpx|aiohttp|websockets?)\b|\brequests\.[a-z]|\bfetch\(")
_ABSOLUTE = re.compile(r"(?<![\w.:/$])/(?=[\w.~+@%=,-])[\w./~+@%=,-]*")
_DOUBLE_SLASH = re.compile(r"(?<![\w.:/$])//+")
_HOME = re.compile(r"(?<![\w$])~[\w./-]*|\$\{?HOME\b")
_PARENT = re.compile(r"(?<![\w.])\.\.(?![\w.])")
_BARE_CD = re.compile(r"(?<![\w./-])cd(?:\s*$|\s*[;&|]|\s+[-/~])")
_EXEC = re.compile(r"\b(subprocess|os\.system|os\.popen|os\.exec\w*|popen|eval|exec|sudo|osascript|launchctl|"
                   r"xargs|ftplib|smtplib|paramiko)\b|\b(ba|z)?sh\s+-c\b")
_TEMP_ROOTS = ("/tmp", "/var/folders", "/dev/null", "/dev/stdout", "/dev/stderr")

_SAFE_IMPORTS = frozenset({"pathlib", "re", "json", "sys", "textwrap", "io", "difflib", "collections", "itertools",
                           "typing", "string", "ast"})
_PY_DANGER = re.compile(r"\b(os|shutil|subprocess|ctypes|importlib|socket|pty|signal|builtins)\b|rmtree|unlink|rmdir|"
                        r"\.remove\(|rename|chmod|chown|symlink|expanduser|home\(|environ|getenv|\beval\b|\bexec\b|"
                        r"\bcompile\b|__import__|getattr|globals|sys\.modules")
_PY_IMPORT = re.compile(r"^\s*(?:from\s+([\w.]+)\s+import|import\s+([\w.,\s]+?))\s*(?:#.*)?$", re.MULTILINE)
_HEREDOC_HEAD = re.compile(
    r"^(?:python3?\s+-|cat\s+>>?\s*(?P<target>\S+))\s*<<-?\s*(?P<q>['\"]?)\\?(?P<tag>\w+)(?P=q)\s*$")
_SAFE_CMDS = frozenset({"ls", "cat", "head", "tail", "wc", "grep", "rg", "sort", "uniq", "echo", "printf", "pwd",
                        "true", "false", "test", "[", "basename", "dirname", "diff", "stat", "date", "which", "cut",
                        "tr", "cd", "find"})
_GIT_SAFE = frozenset({"status", "log", "diff", "show", "rev-parse", "rev-list", "ls-files", "add", "commit",
                       "cherry", "merge-base", "blame", "describe", "shortlog", "ls-tree", "cat-file", "show-ref"})
_GIT_BRANCH_OK = frozenset({"--list", "-a", "-r", "-v", "-vv", "--show-current", "--merged", "--no-merged"})
_FIND_BAD = frozenset({"-exec", "-execdir", "-delete", "-ok", "-okdir", "-fprint", "-fprintf"})


def _norm(path: str) -> str:
    path = posixpath.normpath(path)
    return path[len("/private"):] if path.startswith(("/private/tmp", "/private/var", "/private/etc")) else path


def _inside_run(path: str, cwd: str) -> bool:
    """`path` is the run directory, below it, or in a temporary directory."""
    path = _norm(path)
    if any(path == r or path.startswith(r + "/") for r in _TEMP_ROOTS):
        return True
    if not cwd:
        return False
    cwd = _norm(cwd)
    return path == cwd or path.startswith(cwd.rstrip("/") + "/")


def _outside_path(text: str, cwd: str) -> bool:
    if _HOME.search(text) or _PARENT.search(text) or _DOUBLE_SLASH.search(text) or _BARE_CD.search(text):
        return True
    return any(not _inside_run(m.group(0), cwd) for m in _ABSOLUTE.finditer(text))


def _token_ok(tok: str, cwd: str) -> bool:
    """One argument of a shape-proven command stays inside the run and is fully literal."""
    if tok == "$?" or tok == "$TMPDIR" or tok.startswith("$TMPDIR/"):
        return True
    if any(c in tok for c in "$`\\") or tok.startswith("~") or _PARENT.search(tok):
        return False
    if tok.startswith("-") and "/" in tok:
        return False
    if ":/" in tok or "=/" in tok:
        return False
    return not tok.startswith("/") or _inside_run(tok, cwd)


def _segments(command: str) -> list[list[str]] | None:
    """Tokens per command segment (split at ; && || | &), redirections to /dev/null removed; None when not literal."""
    import shlex
    if "\n" in command or "\\" in command:
        return None
    lex = shlex.shlex(command, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""
    try:
        toks = list(lex)
    except ValueError:
        return None
    segs: list[list[str]] = [[]]
    i = 0
    while i < len(toks):
        t = toks[i]
        if t in (";", "&&", "||", "|", "&"):
            segs.append([])
        elif t in (">", ">>", ">&"):
            target = toks[i + 1] if i + 1 < len(toks) else ""
            if target not in ("/dev/null", "1", "2"):
                return None
            if segs[-1] and segs[-1][-1] in ("1", "2"):
                segs[-1].pop()
            i += 1
        elif set(t) <= set("();<>|&") or any(c in t for c in "();<>"):
            return None
        else:
            segs[-1].append(t)
        i += 1
    return [s for s in segs if s] if len(segs) > 1 else None


def _segment_ok(seg: list[str], cwd: str) -> bool:
    prog, args = seg[0], seg[1:]
    if not all(_token_ok(a, cwd) for a in args):
        return False
    if prog == "git":
        while args and args[0] in ("--no-pager", "-C"):
            args = args[2:] if args[0] == "-C" else args[1:]
        if not args:
            return False
        sub, rest = args[0], args[1:]
        if sub in _GIT_SAFE:
            return True
        if sub == "branch":
            return all(a in _GIT_BRANCH_OK for a in rest)
        if sub == "remote":
            return rest in ([], ["-v"])
        if sub == "stash":
            return rest == ["list"]
        if sub == "worktree":
            return rest[:1] == ["list"]
        if sub == "config":
            return rest[:1] == ["--get"]
        return False
    if prog in ("python3", "python"):
        return args[:2] in (["-m", "unittest"], ["-m", "pytest"])
    if prog == "cd":
        return len(args) == 1 and args[0] != "-"
    if prog == "find":
        return not _FIND_BAD.intersection(args)
    return prog in _SAFE_CMDS


def _is_multi(command: str, cwd: str) -> bool:
    segs = _segments(command)
    return segs is not None and all(_segment_ok(s, cwd) for s in segs)


def _is_heredoc(command: str, cwd: str) -> bool:
    head, _, rest = command.partition("\n")
    m = _HEREDOC_HEAD.match(head.strip())
    if not m or not rest:
        return False
    target = m["target"]
    if target is not None and not (
            _token_ok(target, cwd) and "$" not in target.replace("$TMPDIR/", "", 1) and ".git" not in target):
        return False
    lines = rest.split("\n")
    if m["tag"] not in lines:
        return False
    cut = lines.index(m["tag"])
    body, trailer = "\n".join(lines[:cut]), "\n".join(lines[cut + 1:]).strip()
    if trailer:
        return False
    if target is not None:
        return True
    if _PY_DANGER.search(body):
        return False
    for frm, imp in _PY_IMPORT.findall(body):
        mods = [frm] if frm else [x.strip().split(" ")[0] for x in imp.split(",")]
        if not all(mod.split(".")[0] in _SAFE_IMPORTS for mod in mods if mod):
            return False
    return True


def command_kind(command: str, cwd: str = "") -> str:
    """Structural kind of a denied shell command (see the block comment above); `cwd` is the run directory."""
    if _PUSH.search(command):
        return "push"
    if _CREDENTIAL.search(command):
        return "credential"
    if _NETWORK.search(command):
        return "network"
    if _outside_path(command, cwd):
        return "outside-path"
    if _EXEC.search(command):
        return "unknown"
    if _is_heredoc(command, cwd):
        return "heredoc"
    return "multi" if _is_multi(command, cwd) else "unknown"


def _path_kind(path: str, cwd: str) -> str:
    if path.startswith("~") or _PARENT.search(path):
        return "outside-path"
    if path.startswith("/") and not _inside_run(path, cwd):
        return "outside-path"
    return "unknown"


def _denials(result_event: dict | None, cwd: str = "") -> tuple[dict, ...]:
    """Structural view of `permission_denials`: the tool, a command prefix (first word of a shell
    command) or a path class (relative, home or absolute), and a `kind` (see above); never the
    command text or path. Every denial is kept, whatever its kind."""
    raw = (result_event or {}).get("permission_denials")
    out = []
    for item in raw if isinstance(raw, list) else ():
        if not (isinstance(item, dict) and isinstance(item.get("tool_name"), str)):
            continue
        d: dict[str, Any] = {"tool": item["tool_name"], "source": "policy"}
        tin = item.get("tool_input") if isinstance(item.get("tool_input"), dict) else {}
        cmd = tin.get("command")
        kind = "unknown"
        if isinstance(cmd, str) and cmd.split():
            d["command_prefix"] = cmd.split()[0][:40]
            kind = command_kind(cmd, cwd)
        path = tin.get("file_path") or tin.get("path")
        if isinstance(path, str) and path:
            d["path_class"] = "home" if path.startswith("~") else "absolute" if path.startswith("/") else "relative"
            kind = _path_kind(path, cwd)
        if item["tool_name"] in ("WebFetch", "WebSearch"):
            kind = "network"
        d["kind"] = kind
        out.append(d)
    return tuple(out)


def parse_stream(lines: Iterable[str], exit_code: int = 0) -> RunnerResult:
    """Parse Claude Code `--output-format stream-json` lines into a RunnerResult."""
    result_event = None
    session_id = None
    tool_calls: list[str] = []
    rejected: dict | None = None
    windows: list[dict] = []
    cwd = ""
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if isinstance(event.get("session_id"), str) and event["session_id"]:
            session_id = event["session_id"]
        if event.get("type") == "system" and event.get("subtype") == "init" and isinstance(event.get("cwd"), str):
            cwd = event["cwd"]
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
    denials = _denials(result_event, cwd)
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
