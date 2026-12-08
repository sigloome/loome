"""pre_tool_use hook: keep secret values in secrets.env away from the model.

Host read-deny rules can translate into OS sandbox read blocks that prevent loome's own
commands (`doctor`, `status`, `secret check`, `secret-exec`) from reading the secrets
file. This hook enforces read, search and shell protection across host tools instead:

- File tools (Read, Edit, Write, MultiEdit, NotebookEdit): block targeting the secrets
  dotenv file(s) (default `~/.loome/secrets.env` and any configured dotenv resolver).
- Search tools (Grep, Glob): block searching the secrets file or an ancestor directory
  that would scan it (such as `~/.loome` or `~`), directing the agent to a subdirectory.
- Bash: block commands referencing or globbing the secrets file directly, invoking
  `secret-headers` (which prints secret values), or wrapping shells, environment dumpers
  or inline/stdin scripts under `secret-exec`, while letting `loome doctor`, `status`,
  `secret check` and legitimate `secret-exec -- <tool>` commands run inside sandboxes.

Standard library only; malformed input is allowed (exit 0) so the session never breaks.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
INSTALL_ROOT = HERE.parents[1]

FILE_TOOLS = {"Read", "Edit", "Write", "MultiEdit", "NotebookEdit"}
SEARCH_TOOLS = {"Grep", "Glob"}

# Commands after `secret-exec --` that would print injected secret values to stdout.
DUMP_COMMANDS = {
    "env", "printenv", "export", "set", "declare", "typeset", "compgen",
    "echo", "printf", "cat", "head", "tail", "grep", "awk", "sed", "tee", "jq",
}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
INLINE_INTERPRETERS = {
    "python": {"-c", "-m"},
    "python3": {"-c", "-m"},
    "node": {"-e", "--eval", "-p", "--print"},
    "ruby": {"-e"},
    "perl": {"-e", "-E"},
}
# Wrapper commands and their options that consume a following argument.
WRAPPERS = {
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U"},
    "env": {"-u", "-C", "-S"},
    "doas": {"-u", "-C"},
    "stdbuf": {"-i", "-o", "-e"},
    "nice": {"-n"},
    "ionice": {"-c", "-n", "-p"},
    "timeout": {"-s", "-k"},
    "xargs": {"-n", "-I", "-L", "-P", "-s", "-d", "-E", "-a"},
    "command": set(),
    "exec": set(),
    "nohup": set(),
    "time": set(),
}


def _configured_dotenvs() -> list[Path]:
    """Protected dotenv files: default ~/.loome/secrets.env, install secrets.env, and any
    dotenv resolver in config/loome.json."""
    home = Path(os.path.expanduser("~"))
    cands: list[Path] = [home / ".loome" / "secrets.env", INSTALL_ROOT / "secrets.env"]
    for cfg in (INSTALL_ROOT / "config" / "loome.json", home / ".loome" / "config" / "loome.json"):
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        resolvers = (data.get("secrets") or {}).get("resolvers") if isinstance(data, dict) else None
        if not isinstance(resolvers, list):
            continue
        for spec in resolvers:
            if isinstance(spec, dict) and isinstance(spec.get("dotenv"), str):
                cands.append(Path(os.path.expanduser(spec["dotenv"])))
    seen: list[Path] = []
    for p in cands:
        for variant in (Path(os.path.normpath(str(p))), Path(os.path.realpath(str(p)))):
            if variant not in seen:
                seen.append(variant)
    return seen


def _resolve(raw: str, cwd: str) -> tuple[Path, Path]:
    expanded = os.path.expanduser(os.path.expandvars(raw))
    full = expanded if os.path.isabs(expanded) else os.path.join(cwd, expanded)
    return Path(os.path.normpath(full)), Path(os.path.realpath(full))


def _matches_secret(raw: str, cwd: str, targets: list[Path]) -> Path | None:
    norm, real = _resolve(raw, cwd)
    for t in targets:
        if norm == t or real == t:
            return t
    return None


def _search_exposes_secret(tool: str, inp: dict, cwd: str, targets: list[Path]) -> str | None:
    raw_path = inp.get("path") or cwd
    if not isinstance(raw_path, str):
        return None
    norm, real = _resolve(raw_path, cwd)
    for t in targets:
        if norm == t or real == t:
            return f"searching {raw_path} targets the secrets file ({t.name})"
        if norm in t.parents or real in t.parents:
            # For Glob, only exempt relative patterns clearly anchored to a safe subdirectory
            # with no brace expansion, negation, escape, or parent traversal (`..`).
            if tool == "Glob":
                pat = inp.get("pattern")
                if (isinstance(pat, str) and not pat.startswith(("/", "!", "~"))
                        and not any(ch in pat for ch in ("{", "}", "\\")) and ".." not in pat):
                    clean_pat = pat
                    while clean_pat.startswith("./"):
                        clean_pat = clean_pat[2:]
                    rel = os.path.relpath(str(t), str(real if real in t.parents else norm))
                    first_pat = clean_pat.split("/", 1)[0]
                    first_rel = rel.split(os.sep, 1)[0]
                    if first_pat and "**" not in first_pat and not fnmatch.fnmatch(first_rel, first_pat):
                        continue
            if tool == "Grep":
                g = inp.get("glob")
                # Never exempt brace globs, negations (`!*.py`), or escapes (`secrets\.env`).
                if (isinstance(g, str) and "/" not in g and "**" not in g
                        and not any(ch in g for ch in ("{", "}", "!", "\\"))
                        and not fnmatch.fnmatch(t.name, g)):
                    continue
            return (f"searching {raw_path} would scan {t.name}; search a specific subdirectory "
                    "(such as ~/.loome/core or ~/.loome/install) instead")
    return None


def _strip_obfuscation(cmd: str) -> str:
    return re.sub(r"[\\'\"]", "", cmd)


def _mask_quoted_globs(cmd: str) -> str:
    """Replace glob characters inside quotes with `_`: the shell never expands them (callers allow this
    only for loome's own CLI, since other programs may re-interpret quoted text)."""
    out: list[str] = []
    quote: str | None = None
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        if c == "\\" and quote != "'" and i + 1 < n:
            out.append(cmd[i:i + 2])
            i += 2
            continue
        if quote is None and c in ("'", '"'):
            quote = c
        elif c == quote:
            quote = None
        elif quote and c in "*?[{":
            c = "_"
        out.append(c)
        i += 1
    return "".join(out)


def _is_loome_cli(cmd: str) -> bool:
    """True for one simple `python3 [-B] <loome install>/core/delivery-workflow/delivery.py|install/loome.py ...`
    command: no separators, redirects, substitutions or newlines anywhere."""
    if re.search(r"[;&|<>`\n]|\$\(", cmd):
        return False
    try:
        words = shlex.split(cmd)
    except ValueError:
        return False
    if words[:1] not in (["python3"], ["python"]):
        return False
    rest = words[1:]
    if rest[:1] == ["-B"]:
        rest = rest[1:]
    if not rest:
        return False
    script = os.path.expandvars(os.path.expanduser(rest[0]))
    home = os.path.expanduser("~")
    roots = [os.path.join(home, ".loome"), str(INSTALL_ROOT)]
    return any(os.path.normpath(script) == os.path.join(r, sub)
               for r in roots for sub in ("core/delivery-workflow/delivery.py", "install/loome.py"))


def _strip_comments(cmd: str) -> str:
    """Drop shell `#` comments outside quotes so an apostrophe in a comment never breaks shlex."""
    out: list[str] = []
    quote: str | None = None
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        if quote == "'":
            if c == "'":
                quote = None
            out.append(c)
            i += 1
        elif quote == '"':
            if c == "\\" and i + 1 < n:
                out.append(cmd[i:i + 2])
                i += 2
                continue
            if c == '"':
                quote = None
            out.append(c)
            i += 1
        else:
            if c == "\\" and i + 1 < n:
                out.append(cmd[i:i + 2])
                i += 2
                continue
            if c in ("'", '"'):
                quote = c
                out.append(c)
                i += 1
                continue
            if c == "#" and (not out or out[-1] in (" ", "\t", "\n", ";", "&", "|", "(", ")")):
                end = cmd.find("\n", i)
                i = n if end < 0 else end
                continue
            out.append(c)
            i += 1
    return "".join(out)


def _split_segments(cmd: str) -> list[list[str]]:
    lex = shlex.shlex(_strip_comments(cmd).replace("\n", " ; "), posix=True,
                      punctuation_chars=";&|()<>`")
    lex.whitespace_split = True
    lex.commenters = ""
    seps = set(";&|()<>`")
    segs: list[list[str]] = []
    cur: list[str] = []
    for tok in lex:
        if tok in {";", "&&", "||", "|", "&", "\n", "(", ")", "<", ">", "`"} or set(tok) <= seps:
            if cur:
                segs.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        segs.append(cur)
    return segs


def _unwrap(words: list[str]) -> list[str]:
    """Strip leading env assignments and wrapper commands (`nice`, `nohup`, `timeout`, `env`, ...)."""
    while words:
        w = words[0]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w):
            words = words[1:]
            continue
        base = os.path.basename(w)
        if base not in WRAPPERS:
            break
        # Bare `env` with no wrapped command dumps the environment itself.
        if base == "env" and len(words) == 1:
            return words
        value_opts = WRAPPERS[base]
        is_timeout = base == "timeout"
        rest = words[1:]
        while rest and rest[0].startswith("-") and rest[0] != "--":
            takes = rest[0] in value_opts
            rest = rest[1:]
            if takes and rest:
                rest = rest[1:]
        if rest and rest[0] == "--":
            rest = rest[1:]
        if is_timeout and rest:
            rest = rest[1:]  # duration argument
        while base == "env" and rest and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", rest[0]):
            rest = rest[1:]
        if not rest:
            return words  # wrapper alone (e.g. `env -i`) dumps or does nothing safe
        words = rest
    return words


def _is_dumper(wrapped: list[str], has_stdin_feed: bool) -> bool:
    words = _unwrap(wrapped)
    if not words:
        return True
    prog = os.path.basename(words[0])
    rest = words[1:]
    if prog in DUMP_COMMANDS or prog in SHELLS:
        return True
    if prog in INLINE_INTERPRETERS or re.match(r"^python[0-9.]*$", prog):
        flags = INLINE_INTERPRETERS.get(prog, {"-c", "-m"})
        if not rest or has_stdin_feed:
            return True
        for arg in rest:
            if arg == "-":
                return True
            if arg == "--":
                break
            if arg in flags or arg.split("=", 1)[0] in flags:
                return True
            if arg.startswith("-") and not arg.startswith("--") and any(
                    len(f) == 2 and f[1] in arg[1:] for f in flags):
                return True
    return False


def _globs_secret_dir(stripped: str, targets: list[Path]) -> bool:
    """True when a command globs or brace-expands directly inside a directory holding a secret file."""
    parent_markers: set[str] = set()
    for t in targets:
        parent_markers.add(t.parent.name)
        parent_markers.add(str(t.parent))
    for marker in sorted(parent_markers):
        if not marker or marker == "/":
            continue
        # e.g. `cat ~/.loome/sec*`, `cat ~/.loome/{sec,}rets.env`, `cat ~/.loome/**/*.env`
        if re.search(rf"{re.escape(marker)}/[^\s;&|/]*[\*?\[\{{]", stripped):
            return True
        if re.search(rf"{re.escape(marker)}/[^\s;&|]*(?:\*\*|\.\.)", stripped):
            return True
        # e.g. `cd ~/.loome && cat s*` (but not `cd ~/.loome/core && ls *.py`)
        if re.search(rf"\bcd\s+[^\n;&|]*{re.escape(marker)}/?(?:\s|;|&|\||$)", stripped) \
                and re.search(r"[\*?\[\{]", stripped):
            return True
    return False


def _bash_reason(cmd: str, targets: list[Path]) -> str | None:
    stripped = _strip_obfuscation(cmd)
    names = sorted({t.name for t in targets})
    for name in names:
        if re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(name)}(?![A-Za-z0-9_.-])", stripped):
            return f"Bash command references {name}"
    if _globs_secret_dir(_strip_obfuscation(_mask_quoted_globs(cmd) if _is_loome_cli(cmd) else cmd), targets):
        return "Bash command globs files directly inside the secrets directory"

    mentions_helper = bool(re.search(r"(?<![A-Za-z0-9_-])secret-(headers|exec)(?![A-Za-z0-9_-])", stripped))
    try:
        segs = _split_segments(cmd)
    except ValueError:
        if mentions_helper:
            return "unparseable Bash command referencing secret-exec / secret-headers"
        return None
    has_stdin_feed = bool(re.search(r"(?:\||<<<|<<|<)", _strip_comments(cmd)))
    for words in segs:
        if "secret-headers" in words:
            return "running `loome secret-headers` directly prints secret values"
        if "secret-exec" in words:
            idx = words.index("secret-exec")
            after = words[idx + 1:]
            if "--" not in after:
                return "`loome secret-exec` without `-- COMMAND` is not allowed"
            wrapped = after[after.index("--") + 1:]
            if _is_dumper(wrapped, has_stdin_feed):
                return ("`loome secret-exec` cannot wrap a shell, stdin interpreter or environment "
                        "dumper that could print secret values")
    return None


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return 0
    if not isinstance(data, dict):
        return 0
    tool = data.get("tool_name")
    inp = data.get("tool_input") or {}
    if not isinstance(tool, str) or not isinstance(inp, dict):
        return 0
    raw_cwd = data.get("cwd")
    cwd = raw_cwd if isinstance(raw_cwd, str) and raw_cwd else os.getcwd()
    targets = _configured_dotenvs()
    reason = None
    if tool in FILE_TOOLS:
        for key in ("file_path", "notebook_path", "path"):
            val = inp.get(key)
            if isinstance(val, str):
                hit = _matches_secret(val, cwd, targets)
                if hit is not None:
                    reason = f"{tool} on {hit.name} is blocked"
                    break
    elif tool in SEARCH_TOOLS:
        reason = _search_exposes_secret(tool, inp, cwd, targets)
    elif tool == "Bash":
        cmd = inp.get("command")
        if isinstance(cmd, str):
            reason = _bash_reason(cmd, targets)
    if not reason:
        return 0
    print(f"secret-guard: {reason}. Secret values stay out of the model's context; "
          "use `loome secret check` to inspect names, `loome doctor`/`status` for health, "
          "or ask the user to run `loome secret set NAME`.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    import hook_timing

    sys.exit(hook_timing.run("secret_guard", main))
