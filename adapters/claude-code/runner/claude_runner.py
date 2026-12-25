"""Claude Code headless runner (`claude -p`) implementing core/runner."""

from __future__ import annotations

import json
import os
import posixpath
import re
import shutil
import subprocess
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from core.runner.port import Preflight, RunnerRequest, RunnerResult


# Tools of a development run (the adapter maps the host-neutral `write_access` + `sandbox`).
DEV_TOOLS = ("Bash", "Edit", "Write", "Read", "Grep", "Glob")
LOOME_ROOT = Path(__file__).resolve().parents[3]
_DEV_GUARD_SPECS = (
    ("rm-guard", "Bash", "rm_guard.py"),
    ("secret-guard", "Read|Edit|Write|MultiEdit|NotebookEdit|Grep|Glob|Bash", "secret_guard.py"),
)
_SENSITIVE_HOME_PATHS = (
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
_FORBIDDEN_DIR_CHARS = frozenset("*?[]()")


def _safe_read_only_dir(directory: Path) -> Path | None:
    """Validate `read_only_dirs` entry: existing non-symlink dir not overlapping `$HOME`, `/`, or sensitive paths."""
    if not isinstance(directory, Path):
        directory = Path(directory)
    raw_str = str(directory)
    if not directory.is_absolute() or directory.is_symlink() or not directory.is_dir():
        return None
    if any(ch in _FORBIDDEN_DIR_CHARS or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_str):
        return None
    try:
        resolved = directory.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    if any(ch in _FORBIDDEN_DIR_CHARS or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in str(resolved)):
        return None
    raw_home = Path.home()
    resolved_home = raw_home.resolve()
    if resolved in (Path("/"), raw_home, resolved_home):
        return None
    if resolved in raw_home.parents or resolved in resolved_home.parents:
        return None
    for rel in _SENSITIVE_HOME_PATHS:
        for base in (raw_home, resolved_home):
            cand = base / rel
            targets = [cand]
            try:
                targets.append(cand.resolve())
            except (OSError, RuntimeError):
                pass
            for target in targets:
                if resolved == target or target in resolved.parents or resolved in target.parents:
                    return None
    return resolved


def _dev_guard_hooks(loome_root: Path = LOOME_ROOT) -> list[dict[str, Any]]:
    """PreToolUse rm-guard and secret-guard hook entries for unsandboxed dev runs (D-02a97955)."""
    escaped_root = re.sub(r'([\\"$`])', r"\\\1", str(loome_root))
    pointers_path = loome_root / "core" / "hooks" / "pointers.json"
    try:
        raw = json.loads(pointers_path.read_text(encoding="utf-8"))
        specs = (raw.get("pointers") if isinstance(raw, dict) else None) or []
    except (OSError, ValueError):
        specs = []
    if not isinstance(specs, list):
        specs = []
    by_id = {s.get("id"): s for s in specs if isinstance(s, dict) and s.get("event") == "pre_tool_use"}
    entries: list[dict[str, Any]] = []
    for hook_id, default_matcher, script in _DEV_GUARD_SPECS:
        spec = by_id.get(hook_id)
        matcher = spec.get("matcher") if isinstance(spec, dict) and isinstance(spec.get("matcher"), str) else default_matcher
        cmd = (spec.get("command") if isinstance(spec, dict) and isinstance(spec.get("command"), str)
               else f'f="{{loome}}/core/hooks/{script}"; [ -f "$f" ] || exit 0; exec python3 "$f"')
        entries.append({
            "matcher": matcher,
            "hooks": [{"type": "command", "command": cmd.replace("{loome}", escaped_root)}],
        })
    return entries


def _with_dev_guard_hooks(settings: dict[str, Any]) -> None:
    """Merge rm-guard and secret-guard PreToolUse entries into `settings['hooks']` without mutating caller dicts."""
    # Ensure caller-supplied settings cannot neutralize the injected guard hooks.
    settings.pop("disableAllHooks", None)
    hooks = dict(settings.get("hooks")) if isinstance(settings.get("hooks"), dict) else {}
    pre = list(hooks.get("PreToolUse")) if isinstance(hooks.get("PreToolUse"), list) else []
    for entry in _dev_guard_hooks():
        if entry not in pre:
            pre.append(entry)
    hooks["PreToolUse"] = pre
    settings["hooks"] = hooks


class ClaudeRunner:
    """Builds `claude -p` commands and parses `stream-json` output."""

    host = "claude-code"
    supports_tool_filter = True  # --tools enforces an explicit list even on a resumed session
    assigns_session_id = True  # `--session-id` lets the scheduler record the session before launch
    supports_read_only = True
    read_only_tools = ("Read", "Grep", "Glob")  # tools of a restricted run that can only read files in its cwd

    def build_argv(self, request: RunnerRequest, binary: Path | str | None = None) -> list[str]:
        exe = str(binary) if binary is not None else self.binary()
        argv = [exe, "-p"]
        # D-02a97955: unsandboxed write-enabled dev runs use `bypassPermissions` (dontAsk without
        # sandbox denies Bash). Claude Code's `--restricted` refuses `bypassPermissions`, so omit
        # `--restricted` here while keeping `--strict-mcp-config`, `--setting-sources ""`,
        # `DEV_TOOLS`, `.git/**` `--disallowedTools`, and PreToolUse `rm-guard`/`secret-guard` hooks
        # (autopilot item/repro runs execute inside a remote-stripped clone; standalone `run start`
        # / `--scheduled` runs execute in `--cwd`). Under `bypassPermissions`, `--allowedTools` only
        # auto-approves; protection comes from `--disallowedTools`, PreToolUse guard hooks, and the
        # clone boundary. Opt-in `sandbox=True`, read-only (`write_access=False`), and restricted
        # (`write_access=None`) runs keep `--restricted` and stay in `dontAsk`.
        unsandboxed_dev = bool(request.write_access is True and not request.sandbox)
        if request.restricted and not unsandboxed_dev:
            argv.append("--restricted")
        if request.strict_mcp_config:
            argv.append("--strict-mcp-config")
        argv.extend(["--setting-sources", ",".join(request.setting_sources)])
        permission_mode = "bypassPermissions" if unsandboxed_dev else "dontAsk"
        argv.extend([
            "--permission-mode", permission_mode,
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
        seen_dirs: set[str] = set()
        validated_ro = (
            []
            if getattr(request, "restricted", False)
            else [p for d in request.read_only_dirs if (p := _safe_read_only_dir(d)) is not None]
        )
        for directory in (*request.add_dirs, *validated_ro):
            d_str = str(directory)
            if d_str not in seen_dirs:
                seen_dirs.add(d_str)
                argv.extend(["--add-dir", d_str])
        if request.mcp_config:
            argv.extend(["--mcp-config", json.dumps(request.mcp_config)])
        settings = dict(request.settings or {})
        if request.sandbox and request.write_access is not False:
            # Sandboxed Bash is auto-allowed; a command that tries to leave the sandbox is not
            # retried unsandboxed, so `dontAsk` denies it.
            settings["sandbox"] = {**(settings.get("sandbox") or {}), "enabled": True,
                                   "allowUnsandboxedCommands": False, "autoAllowBashIfSandboxed": True}
        elif unsandboxed_dev:
            _with_dev_guard_hooks(settings)
        if settings:
            argv.extend(["--settings", json.dumps(settings)])
        allowed = self._allowed(request)
        if allowed:
            argv.extend(["--allowedTools", ",".join(allowed)])
        denied = self._denied(request)
        if denied:
            argv.extend(["--disallowedTools", ",".join(denied)])
        if request.system_prompt:
            flag = "--system-prompt" if request.replace_system_prompt else "--append-system-prompt"
            argv.extend([flag, request.system_prompt])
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
        """A development run with write access gets the development tools unless it names its own;
        a read-only run (`write_access is False`) gets `read_only_tools` unless it names its own."""
        if request.write_access and not request.tools:
            return DEV_TOOLS
        if request.write_access is False and not request.tools:
            return ClaudeRunner.read_only_tools
        return request.tools

    @staticmethod
    def _allowed(request: RunnerRequest) -> tuple[str, ...]:
        """Pre-approve file edits inside the working directory (`dontAsk`/sandboxed runs rely on
        this; under `bypassPermissions` it is non-restrictive)."""
        allowed = tuple(request.allowed_tools)
        if request.write_access:
            root = str(Path(request.cwd).resolve())
            allowed += (f"Edit(/{root}/**)", f"Write(/{root}/**)")
        return allowed

    @staticmethod
    def _denied(request: RunnerRequest) -> tuple[str, ...]:
        """The edit tools never touch the repository metadata of the working directory (hooks and
        config there run later) or mounted read-only directories; commits go through Bash."""
        if request.write_access:
            root = str(Path(request.cwd).resolve())
            denied = [f"Edit(/{root}/.git/**)", f"Write(/{root}/.git/**)"]
            for ro_dir in request.read_only_dirs:
                safe_dir = _safe_read_only_dir(ro_dir)
                if safe_dir is not None:
                    posix_dir = safe_dir.as_posix().lstrip("/")
                    denied.append(f"Edit(/{posix_dir}/**)")
                    denied.append(f"Write(/{posix_dir}/**)")
            return tuple(denied)
        return ()

    def build_resume_argv(
        self, session_id: str, prompt: str, request: RunnerRequest, binary: Path | str | None = None
    ) -> list[str]:
        """Same configuration as the original start, resuming `session_id` with a new prompt."""
        return self.build_argv(replace(request, resume_session_id=session_id, prompt=prompt), binary)

    def parse_output(self, stdout: str, exit_code: int = 0) -> RunnerResult:
        return parse_stream(stdout.splitlines(), exit_code=exit_code)

    def parse_error_stream(self, stderr: str) -> str:
        """Classify structured or CLI-stream transport errors on stderr."""
        return _transport_code(stderr)

    def preflight(self, request: RunnerRequest) -> Preflight:
        """Logged in? `claude auth status` is local and read-only; only its boolean `loggedIn` is read and the
        rest of its output (account, organisation) is dropped. A configured model, the billing state and the
        network have no status command: they stay unknown and pass. Unreadable output passes."""
        try:
            proc = subprocess.run([self.binary(), "auth", "status", "--json"], capture_output=True, text=True,
                                  timeout=10, stdin=subprocess.DEVNULL)
            status = json.loads(proc.stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            return Preflight()
        if isinstance(status, dict) and status.get("loggedIn") is False:
            return Preflight(False, "config", "logged_out")
        return Preflight()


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
# an allowlist, kept deliberately small: `multi` only for a chain of read-only local commands written
# with plain literal words (no quotes, `$`, globs, braces, backslashes or redirects except to /dev/null),
# `heredoc` only for `cat > <plain relative file> <<'TAG'`. Interpreter scripts are never proven.

GATED_KINDS = ("push", "credential", "network", "outside-path")
SHAPE_KINDS = ("heredoc", "multi")

_PUSH = re.compile(r"\bgit\b[^;&|\n]*\b(push|send-pack)\b")
_CREDENTIAL = re.compile(
    r"\.ssh|\.aws|\.gnupg|\.git/config|\.claude|\.loome|\.netrc|\.npmrc|\.pypirc|\.kube|\.docker/config|\.env|secret|cred|token|"
    r"passw(or)?d|api[_-]?key|private[_-]?key|\.pem\b|id_(rsa|ed25519)|keychain|\.(key|p12|pfx|jks|keystore)\b|\.pgpass|\.p8\b|kubeconfig|service[-_]?account|\.tfstate", re.IGNORECASE)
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
_BARE_CD = re.compile(r"(?<![\w./-])cd(?:\s*$|\s*[;&|]|\s+[-~]|\s+/(?:\s|[;&|]|$))")
_EXEC = re.compile(r"\b(subprocess|os\.system|os\.popen|os\.exec\w*|popen|eval|exec|sudo|osascript|launchctl|"
                   r"xargs|ftplib|smtplib|paramiko)\b|\b(ba|z)?sh\s+-c\b")
_TEMP_ROOTS = ("/tmp", "/var/folders", "/dev/null", "/dev/stdout", "/dev/stderr")

_HEREDOC_HEAD = re.compile(
    r"^cat[ \t]+>>?[ \t]*(?P<target>[\w./-]+)[ \t]*<<[ \t]*(?P<q>['\"])(?P<tag>\w+)(?P=q)[ \t]*$")
_PROTECTED = re.compile(r"(^|/)(AGENTS|CLAUDE|GEMINI)(\.\w+)*\.md$", re.IGNORECASE)
_PLAIN_TEXT = re.compile(r"^[\w%+:,./ \t&|;-]*$")
_PLAIN_WORD = re.compile(r"^[\w%+:,./-]+$")
_REDIRECT = re.compile(r"[ \t]*(?:\d?>[ \t]*/dev/null|2>&1)(?=[ \t;&|]|$)")
_OPTION = re.compile(r"^--?(?:[A-Za-z][\w-]{0,30}|\d{1,4})$")
_SEPARATORS = re.compile(r"&&|\|\||[;&|]")
_READ_ONLY = frozenset({"ls", "cat", "head", "tail", "wc", "echo", "pwd", "true", "false", "test", "[", "basename",
                        "dirname", "diff"})
_GREP_OPTIONS = frozenset({"-n", "-i", "-v", "-c", "-l", "-w", "-q", "-E", "-F"})
_GIT_SAFE = frozenset({"status", "log", "diff", "show", "rev-parse", "rev-list", "ls-files", "cherry", "merge-base",
                       "describe", "shortlog", "ls-tree", "show-ref"})
_GIT_BAD_OPTIONS = ("--output", "--ext-diff", "--textconv", "--no-index", "--open-files-in-pager")
_GIT_BRANCH_OK = frozenset({"--list", "-a", "-r", "-v", "-vv", "--show-current", "--merged", "--no-merged"})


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


def _strip_run(text: str, cwd: str) -> str:
    """`text` with the run directory written as `.`: the run's own location is not evidence about the command."""
    if cwd:
        for c in {cwd.rstrip("/"), _norm(cwd).rstrip("/")}:
            if c:
                text = text.replace(c, ".")
    return text


def _token_ok(tok: str, cwd: str) -> bool:
    """One word of a shape-proven command is plain literal text naming a visible path inside the run."""
    rel = _strip_run(tok, cwd)
    if not _PLAIN_WORD.match(tok) or _PARENT.search(tok) or _CREDENTIAL.search(rel) or _PROTECTED.search(rel):
        return False
    if any(part.startswith(".") and part != "." for part in rel.split("/")):
        return False
    if tok.startswith("-") and "/" in tok or ":/" in tok:
        return False
    return not tok.startswith("/") or _inside_run(tok, cwd)


def _chain(command: str) -> list[list[str]] | None:
    """Words per segment of a plain literal chain; None when the command is not one (or has no separator)."""
    if "\n" in command.rstrip("\n"):
        return None  # a second command line is never part of a proven chain
    text = _REDIRECT.sub(" ", command)
    if not _PLAIN_TEXT.match(text) or not _SEPARATORS.search(text):
        return None
    return [seg.split() for seg in _SEPARATORS.split(text) if seg.split()] or None


def _segment_ok(seg: list[str], cwd: str) -> bool:
    prog, args = seg[0], seg[1:]
    if prog == "git":
        while args[:1] == ["--no-pager"] or (args[:1] == ["-C"] and len(args) > 2 and _token_ok(args[1], cwd)):
            args = args[1:] if args[0] == "--no-pager" else args[2:]
        if not args or any(a.startswith(_GIT_BAD_OPTIONS) for a in args):
            return False
        sub, rest = args[0], args[1:]
        words = [a for a in rest if not a.startswith("-")]
        if not all(_OPTION.match(a) for a in rest if a.startswith("-")) or not all(_token_ok(w, cwd) for w in words):
            return False
        if sub in _GIT_SAFE:
            return True
        if sub == "branch":
            return all(a in _GIT_BRANCH_OK for a in rest)
        return (sub, rest) in (("stash", ["list"]), ("worktree", ["list"]))
    if prog == "cd":
        return len(args) == 1 and re.match(r"^[\w/][\w./-]*$", args[0]) is not None and _token_ok(args[0], cwd)
    if prog == "grep":
        options = [a for a in args if a.startswith("-")]
        return (all(o in _GREP_OPTIONS for o in options)
                and all(_token_ok(a, cwd) for a in args if not a.startswith("-")))
    if prog in _READ_ONLY:
        return (all(_OPTION.match(a) for a in args if a.startswith("-"))
                and all(_token_ok(a, cwd) for a in args if not a.startswith("-")))
    return False


def _is_multi(command: str, cwd: str) -> bool:
    segs = _chain(command)
    return segs is not None and all(_segment_ok(s, cwd) for s in segs)


def _is_heredoc(command: str, cwd: str) -> bool:
    """`cat > <plain visible file in the run> <<'TAG'` with an exact terminator line and nothing after it.

    The tag is quoted (the shell expands nothing in the body) and the target is a literal path that is
    neither protected configuration nor outside the run. Interpreter heredocs (`python3 - <<EOF`) are
    never proven here: what a script does cannot be read from its text, so they stay `unknown`."""
    head, _, rest = command.partition("\n")
    m = _HEREDOC_HEAD.match(head)
    if not m or not rest:
        return False
    target = m["target"]
    if target.startswith("-") or not _token_ok(target, cwd):
        return False
    lines = rest.split("\n")
    if m["tag"] not in lines:
        return False
    return not "\n".join(lines[lines.index(m["tag"]) + 1:]).strip()


def command_kind(command: str, cwd: str = "") -> str:
    """Structural kind of a denied shell command (see the block comment above); `cwd` is the run directory."""
    bare = _strip_run(command, cwd)  # the run's own location is no evidence about the command
    if _PUSH.search(bare):
        return "push"
    if _CREDENTIAL.search(bare):
        return "credential"
    if _NETWORK.search(bare):
        return "network"
    if _outside_path(command, cwd):
        return "outside-path"
    if _EXEC.search(command):
        return "unknown"
    if _is_heredoc(command, cwd):
        return "heredoc"
    return "multi" if _is_multi(command, cwd) else "unknown"


def _path_kind(path: str, cwd: str) -> str:
    if _CREDENTIAL.search(_strip_run(path, cwd)):
        return "credential"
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


_TRANSPORT_RE = re.compile(
    r"tls handshake eof|stream disconnected before completion|connection reset by peer|"
    r"unexpected eof|socket hang up|\b(?:econnreset|etimedout|econnrefused|epipe|enetunreach|eai_again)\b",
    re.IGNORECASE,
)
_SERVICE_ERROR_MAP = {
    "billing_error": "billing_error",
    "billing_hard_limit_reached": "billing_hard_limit_reached",
    "overloaded_error": "overloaded_error",
    "model_not_found": "model_not_found",
    "unsupported_model": "unsupported_model",
    "authentication_error": "auth_error",
    "logged_out": "logged_out",
    "api_connection_error": "transient_network",
    "connection_error": "transient_network",
    "econnreset": "transient_network",
    "etimedout": "transient_network",
    "econnrefused": "transient_network",
    "epipe": "transient_network",
    "enetunreach": "transient_network",
    "eai_again": "transient_network",
}


def _transport_code(text: Any) -> str:
    return "transient_network" if isinstance(text, str) and _TRANSPORT_RE.search(text) else ""


def _reset_iso_from(obj: dict[str, Any]) -> str | None:
    for key in ("resetsAt", "resets_at", "resetAt", "reset_at"):
        iso = to_iso_utc(obj.get(key))
        if iso is not None:
            return iso
    for key in ("resetsInSeconds", "resets_in_seconds", "retryAfter", "retry_after"):
        val = obj.get(key)
        if isinstance(val, str):
            try:
                val = float(val.strip())
            except ValueError:
                val = None
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
            return datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() + float(val), timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
    return None


def parse_stream(lines: Iterable[str], exit_code: int = 0) -> RunnerResult:
    """Parse Claude Code `--output-format stream-json` lines into a RunnerResult."""
    result_event = None
    service_code = ""
    session_id = None
    tool_calls: list[str] = []
    rejected: dict | None = None
    rate_limited = False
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
            err_val = event.get("error")
            if isinstance(err_val, str):
                if err_val in ("rate_limit", "rate_limit_error"):
                    rate_limited = True
                elif err_val.lower() in _SERVICE_ERROR_MAP:
                    service_code = _SERVICE_ERROR_MAP[err_val.lower()]
            content = (event.get("message") or {}).get("content")
            for item in content if isinstance(content, list) else ():
                if isinstance(item, dict) and item.get("type") == "tool_use":
                    name = item.get("name")
                    if isinstance(name, str):
                        tool_calls.append(name)
        elif event.get("type") == "error":
            err_obj = event.get("error") if isinstance(event.get("error"), dict) else {}
            for key in (err_obj.get("code"), err_obj.get("type"), event.get("code")):
                if isinstance(key, str):
                    low = key.lower()
                    if low in ("rate_limit_error", "rate_limit", "rate_limit_exceeded"):
                        rate_limited = True
                        if rejected is None:
                            rejected = err_obj or event
                    elif low in _SERVICE_ERROR_MAP:
                        service_code = _SERVICE_ERROR_MAP[low]
            if not service_code and not rate_limited:
                service_code = _transport_code(err_obj.get("message") or event.get("message")) or service_code
        elif event.get("type") == "result":
            result_event = event
    denials = _denials(result_event, cwd)
    quota_fields: dict[str, Any] = {}
    if (rejected is not None or rate_limited) and (result_event is None or result_event.get("is_error") or exit_code):
        quota_fields = {
            "status": "quota",
            "resume_after": _reset_iso_from(rejected) if rejected else None,
            "quota_window": window_for(rejected.get("rateLimitType")) if rejected else None,
        }
    if result_event is None:
        return RunnerResult(
            text="",
            session_id=session_id,
            exit_code=exit_code,
            is_error=True,
            tool_calls=tuple(tool_calls),
            error_message="no result event in stream",
            error_code=service_code,
            quota_windows=tuple(windows),
            **({"status": "failed"} | quota_fields),
        )
    is_error = bool(exit_code) or bool(result_event.get("is_error"))
    text = str(result_event.get("result") or "")
    if is_error and not service_code and not quota_fields:
        rc = result_event.get("error_code")
        if isinstance(rc, str) and rc.lower() in _SERVICE_ERROR_MAP:
            service_code = _SERVICE_ERROR_MAP[rc.lower()]
        elif _transport_code(text):
            service_code = "transient_network"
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
        error_code=service_code if is_error else "",
        quota_windows=tuple(windows),
        denials=denials,
        **({"status": "failed" if is_error else "done"} | quota_fields),
    )
