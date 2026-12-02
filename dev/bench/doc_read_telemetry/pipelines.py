"""Competing multi-host doc-read extraction pipelines for Track B (B3).

Implements three genuinely distinct extraction strategies behind one common interface:
  - V1 (`v1_regex`): fast regex heuristic over read-command keywords.
  - V2 (`v2_shell_ast`): POSIX shell tokenizer (`shlex`) + command-segment AST parser
    tracking `cd` cwd transitions, redirections, flag values, and write-flag exclusions.
  - V3 (`v3_hybrid_allowlist`): managed-doc allowlist substring match filtered by
    coarse non-write command tokens.

Python standard library only. Tool-neutral core logic; host-specific tool names
are normalized via explicit adapter tables.
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import re
import shlex
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class ReadHit:
    canonical_path: str
    access_kind: str  # "direct" | "shell"
    dedup_key: str


class ManagedDocRegistry:
    """Allowlist of registered managed documentation paths (relative POSIX paths)."""

    def __init__(self, managed_docs: list[str], workspace_root: str = "/workspace", fake_home: str = "/home/devuser"):
        self.workspace_root = posixpath.normpath(workspace_root)
        self.fake_home = posixpath.normpath(fake_home)
        self.managed_docs: frozenset[str] = frozenset(
            posixpath.normpath(p[2:] if p.startswith("./") else p) for p in managed_docs
        )

    def canonicalize(self, raw_path: str, cwd: str) -> str | None:
        """Resolve `raw_path` relative to `cwd` and return canonical repo-relative path if managed."""
        if not raw_path or not isinstance(raw_path, str):
            return None
        cleaned = raw_path.strip()
        if not cleaned or cleaned.startswith("-"):
            return None
        if cleaned.startswith("~/"):
            cleaned = posixpath.join(self.fake_home, cleaned[2:])
        if cleaned.startswith("/"):
            full = posixpath.normpath(cleaned)
        else:
            base = posixpath.normpath(cwd or self.workspace_root)
            full = posixpath.normpath(posixpath.join(base, cleaned))

        root = self.workspace_root.rstrip("/")
        if full == root:
            return None
        if full.startswith(root + "/"):
            rel = full[len(root) + 1 :]
        elif not cleaned.startswith("/") and posixpath.normpath(cleaned) in self.managed_docs:
            rel = posixpath.normpath(cleaned)
        else:
            return None
        return rel if rel in self.managed_docs else None


def make_dedup_key(host: str, session_id: str, call_id: str, canonical_path: str) -> str:
    """RFC §9.1 idempotent dedup key: sha1(host, session_id, tool_call_id, canonical_rel_path)."""
    payload = f"{host}\0{session_id}\0{call_id}\0{canonical_path}".encode("utf-8")
    return hashlib.sha1(payload).hexdigest()


def _build_hits(event: dict, paths: list[str], access_kind: str) -> list[ReadHit]:
    seen: set[str] = set()
    hits: list[ReadHit] = []
    host = str(event.get("host") or "")
    session_id = str(event.get("session_id") or "")
    call_id = str(event.get("call_id") or "")
    for p in paths:
        if p in seen:
            continue
        seen.add(p)
        hits.append(ReadHit(p, access_kind, make_dedup_key(host, session_id, call_id, p)))
    return hits


DIRECT_READ_TOOLS = frozenset({"Read", "view_file", "read_file"})
DIRECT_SEARCH_TOOLS = frozenset({"Grep"})
DIRECT_WRITE_TOOLS = frozenset({
    "Write", "Edit", "MultiEdit", "write_file", "write_to_file",
    "edit_file", "replace_file_content", "multi_replace_file_content", "apply_patch",
})
SHELL_TOOLS = frozenset({"Bash", "bash", "run_command", "exec_command", "shell", "run_shell", "local_shell"})


def _extract_direct_path(args: dict) -> str:
    for key in ("file_path", "TargetFile", "AbsolutePath", "Path", "path"):
        val = args.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def _effective_cwd(event: dict, registry: ManagedDocRegistry) -> str:
    base = str(event.get("cwd") or registry.workspace_root)
    args = event.get("args") or {}
    tool_cwd = args.get("Cwd") or args.get("workdir")
    if isinstance(tool_cwd, str) and tool_cwd:
        if tool_cwd.startswith("/"):
            return posixpath.normpath(tool_cwd)
        return posixpath.normpath(posixpath.join(base, tool_cwd))
    return posixpath.normpath(base)


def _extract_shell_command(args: dict) -> str:
    for key in ("command", "CommandLine", "cmd"):
        val = args.get(key)
        if isinstance(val, str):
            return val
        if isinstance(val, list) and val:
            # Handle Codex `shell` argv style: ["bash", "-lc", "<script>"]
            if len(val) >= 3 and os.path.basename(str(val[0])) in ("sh", "bash", "zsh") and str(val[1]) in ("-c", "-lc", "-cl"):
                return str(val[2])
            return shlex.join(str(x) for x in val)
    return ""


def _extract_direct_tool(event: dict, registry: ManagedDocRegistry) -> list[ReadHit] | None:
    """Shared direct-tool normalization across all pipelines; returns None for shell tools."""
    tool = str(event.get("tool") or "")
    args = event.get("args") or {}
    if tool in DIRECT_WRITE_TOOLS:
        return []
    cwd = _effective_cwd(event, registry)
    if tool in DIRECT_READ_TOOLS:
        canon = registry.canonicalize(_extract_direct_path(args), cwd)
        return _build_hits(event, [canon] if canon else [], "direct")
    if tool in DIRECT_SEARCH_TOOLS:
        # Grep path argument only; ignore search pattern.
        raw = args.get("path")
        canon = registry.canonicalize(raw, cwd) if isinstance(raw, str) else None
        return _build_hits(event, [canon] if canon else [], "direct")
    if tool in SHELL_TOOLS:
        return None
    return []


# ---------------------------------------------------------------------------
# V1: Regex Heuristic
# ---------------------------------------------------------------------------

_V1_READ_CMD_RE = re.compile(
    r"(?:^|[;&|]\s*)"
    r"(?P<cmd>cat|head|tail|sed|nl|less|more|bat|rg|grep|awk|wc)\b"
    r"(?P<rest>[^;&|\n]*)",
    re.MULTILINE,
)
_V1_TOKEN_RE = re.compile(r"[^\s'\"<>]+")


def extract_v1_regex(event: dict, registry: ManagedDocRegistry) -> list[ReadHit]:
    """V1: Fast regex matching path-like tokens after read-command keywords.

    Does not track `cd` state across segments, splits spaces in quoted paths,
    and cannot reliably distinguish redirect targets or `-i` in-place edits.
    """
    direct = _extract_direct_tool(event, registry)
    if direct is not None:
        return direct
    cmd = _extract_shell_command(event.get("args") or {})
    if not cmd:
        return []
    cwd = _effective_cwd(event, registry)
    found: list[str] = []
    for match in _V1_READ_CMD_RE.finditer(cmd):
        rest = match.group("rest")
        for tok in _V1_TOKEN_RE.findall(rest):
            if tok.startswith("-"):
                continue
            canon = registry.canonicalize(tok, cwd)
            if canon:
                found.append(canon)
    return _build_hits(event, found, "shell")


# ---------------------------------------------------------------------------
# V2: POSIX Shell Tokenizer (`shlex`) + Command-Segment AST Parser
# ---------------------------------------------------------------------------

_SIMPLE_READ_CMDS = frozenset({
    "cat", "head", "tail", "nl", "less", "more", "bat", "view",
    "wc", "cut", "sort", "uniq", "fold", "strings", "tr",
})
_READ_FLAGS_WITH_ARG = {
    "head": frozenset({"-n", "-c", "--lines", "--bytes"}),
    "tail": frozenset({"-n", "-c", "--lines", "--bytes"}),
    "nl": frozenset({"-b", "-d", "-f", "-h", "-i", "-l", "-n", "-s", "-v", "-w"}),
    "cut": frozenset({"-b", "-c", "-d", "-f"}),
    "sort": frozenset({"-k", "-t", "-o", "-T"}),
    "fold": frozenset({"-w"}),
    "bat": frozenset({"-r", "-l", "--line-range", "--language", "--style", "--theme"}),
}
_SEARCH_CMDS = frozenset({"rg", "grep", "egrep", "fgrep", "ag", "ack"})
_SEARCH_FLAGS_WITH_ARG = frozenset({
    "-m", "-A", "-B", "-C", "-g", "-t", "-T", "-d", "-D",
    "--max-count", "--after-context", "--before-context", "--context",
    "--glob", "--iglob", "--type", "--type-not", "--include", "--exclude",
    "--exclude-dir", "--color", "--colour",
})
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_WRAPPER_CMDS = frozenset({"env", "command", "builtin", "nohup", "time", "nice"})
_HEREDOC_HEADER_RE = re.compile(r"<<-?\s*['\"]?([A-Za-z0-9_]+)['\"]?")

# Structural script-read/write patterns for python -c / node -e one-liners
_PY_OPEN_RE = re.compile(
    r"""open\(\s*(['"])(?P<path>[^'"]+)\1(?:\s*,\s*(['"])(?P<mode>[^'"]*)\3)?"""
)
_PY_PATH_READ_RE = re.compile(
    r"""Path\(\s*(['"])(?P<path>[^'"]+)\1\s*\)\.(?:read_text|read_bytes)\("""
)
_NODE_READ_RE = re.compile(
    r"""readFile(?:Sync)?\(\s*(['"])(?P<path>[^'"]+)\1"""
)


def _strip_heredoc_bodies(cmd: str) -> str:
    """Remove heredoc body lines so shell tokenization sees only the command line."""
    lines = cmd.splitlines()
    if len(lines) <= 1:
        return cmd
    out: list[str] = []
    delim: str | None = None
    for line in lines:
        if delim is not None:
            if line.strip() == delim:
                delim = None
            continue
        out.append(line)
        m = _HEREDOC_HEADER_RE.search(line)
        if m:
            delim = m.group(1)
    return "\n".join(out)


def _tokenize_shell(cmd: str) -> list[str]:
    """Tokenize POSIX shell command preserving quotes, escaped spaces, and control operators."""
    cleaned = _strip_heredoc_bodies(cmd)
    lex = shlex.shlex(cleaned, posix=True, punctuation_chars=";&|<>")
    lex.whitespace_split = True
    lex.commenters = "#"
    try:
        return list(lex)
    except ValueError:
        # Unclosed quote fallback: split safely without crashing.
        return cleaned.split()


def _split_segments(tokens: list[str]) -> list[list[str]]:
    """Split shell token list into command segments on `;`, `&&`, `||`, `|`, `&`."""
    seps = {";", "&&", "||", "|", "&"}
    segments: list[list[str]] = []
    cur: list[str] = []
    for tok in tokens:
        if tok in seps:
            if cur:
                segments.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        segments.append(cur)
    return segments


def _extract_redirections(tokens: list[str]) -> tuple[list[str], list[str]]:
    """Separate redirections from positional/option tokens.

    Returns (clean_tokens, stdin_read_paths). Output redirects (`>`, `>>`) are discarded.
    """
    clean: list[str] = []
    stdin_paths: list[str] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        # Handle fd-prefixed redirects like `2>` or `1>>` split as ["2", ">", "file"]
        if tok.isdigit() and i + 1 < n and tokens[i + 1] in (">", ">>", ">|", "&>", "<"):
            op = tokens[i + 1]
            if op == "<" and i + 2 < n:
                stdin_paths.append(tokens[i + 2])
            i += 3
            continue
        if tok in (">", ">>", ">|", "&>", ">&"):
            i += 2
            continue
        if tok in ("<<", "<<-", "<<<"):
            i += 2
            continue
        if tok == "<":
            if i + 1 < n:
                stdin_paths.append(tokens[i + 1])
            i += 2
            continue
        # Handle attached redirect operators like `>/tmp/out` or `<docs/a.md`
        if tok.startswith((">>", ">", "&>", "1>", "2>")):
            i += 1
            continue
        if tok.startswith("<") and not tok.startswith("<<"):
            target = tok[1:]
            if target:
                stdin_paths.append(target)
            i += 1
            continue
        clean.append(tok)
        i += 1
    return clean, stdin_paths


def _parse_sed(args: list[str]) -> list[str]:
    """Extract read file arguments for `sed`, rejecting all in-place edit forms (`-i`, `--in-place`)."""
    has_expr_flag = False
    positional: list[str] = []
    read_files: list[str] = []
    i = 0
    end_opts = False
    while i < len(args):
        tok = args[i]
        if end_opts:
            positional.append(tok)
            i += 1
            continue
        if tok == "--":
            end_opts = True
            i += 1
            continue
        if tok == "--in-place" or tok.startswith("--in-place="):
            return []
        if tok.startswith("-") and not tok.startswith("--") and len(tok) >= 2:
            # Handle `-i`, `-i.bak`, `-ni`, `-Ei`, etc.
            if tok == "-i" or tok.startswith("-i") or ("i" in tok[1:] and not tok.startswith(("-e", "-f"))):
                return []
            if tok in ("-e", "-f"):
                has_expr_flag = True
                if tok == "-f" and i + 1 < len(args):
                    read_files.append(args[i + 1])
                i += 2
                continue
            if tok.startswith("-e"):
                has_expr_flag = True
                i += 1
                continue
            if tok.startswith("-f"):
                has_expr_flag = True
                read_files.append(tok[2:])
                i += 1
                continue
            i += 1
            continue
        if tok in ("--expression", "--file"):
            has_expr_flag = True
            if tok == "--file" and i + 1 < len(args):
                read_files.append(args[i + 1])
            i += 2
            continue
        if tok.startswith(("--expression=", "--file=")):
            has_expr_flag = True
            if tok.startswith("--file="):
                read_files.append(tok.split("=", 1)[1])
            i += 1
            continue
        positional.append(tok)
        i += 1

    # Without -e/-f, the first positional argument is the sed script, not a file.
    if not has_expr_flag and positional:
        positional = positional[1:]
    return read_files + positional


def _parse_search(args: list[str]) -> list[str]:
    """Extract target file paths for `rg`/`grep`, skipping pattern and option values."""
    has_pattern_flag = False
    positional: list[str] = []
    read_files: list[str] = []
    i = 0
    end_opts = False
    while i < len(args):
        tok = args[i]
        if end_opts:
            positional.append(tok)
            i += 1
            continue
        if tok == "--":
            end_opts = True
            i += 1
            continue
        if tok in ("-e", "--regexp"):
            has_pattern_flag = True
            i += 2
            continue
        if tok in ("-f", "--file"):
            has_pattern_flag = True
            if i + 1 < len(args):
                read_files.append(args[i + 1])
            i += 2
            continue
        if tok.startswith(("--regexp=", "--file=")):
            has_pattern_flag = True
            if tok.startswith("--file="):
                read_files.append(tok.split("=", 1)[1])
            i += 1
            continue
        if tok in _SEARCH_FLAGS_WITH_ARG:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        positional.append(tok)
        i += 1

    if not has_pattern_flag and positional:
        positional = positional[1:]
    return read_files + positional


def _parse_awk(args: list[str]) -> list[str]:
    """Extract input files for `awk`/`gawk`/`mawk`, skipping program string."""
    has_prog_file = False
    positional: list[str] = []
    read_files: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok in ("-F", "-v"):
            i += 2
            continue
        if tok == "-f":
            has_prog_file = True
            if i + 1 < len(args):
                read_files.append(args[i + 1])
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        positional.append(tok)
        i += 1
    if not has_prog_file and positional:
        positional = positional[1:]
    return read_files + positional


def _parse_simple_read(cmd_name: str, args: list[str]) -> list[str]:
    """Extract file operands from pure read commands (`cat`, `head`, `tail`, `nl`, etc.)."""
    flags_with_arg = _READ_FLAGS_WITH_ARG.get(cmd_name, frozenset())
    files: list[str] = []
    i = 0
    end_opts = False
    while i < len(args):
        tok = args[i]
        if end_opts:
            files.append(tok)
            i += 1
            continue
        if tok == "--":
            end_opts = True
            i += 1
            continue
        if tok in flags_with_arg:
            i += 2
            continue
        if tok.startswith("-") and tok != "-":
            i += 1
            continue
        if tok != "-":
            files.append(tok)
        i += 1
    return files


def _parse_git(args: list[str], cwd: str, registry: ManagedDocRegistry) -> list[str]:
    """Extract read doc paths only for `git show <rev>:<path>` (ignoring status/commit/rm)."""
    git_cwd = cwd
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "-C" and i + 1 < len(args):
            target = args[i + 1]
            git_cwd = posixpath.normpath(target if target.startswith("/") else posixpath.join(git_cwd, target))
            i += 2
            continue
        if tok in ("-c", "--git-dir", "--work-tree") and i + 1 < len(args):
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        break
    if i >= len(args):
        return []
    subcmd = args[i]
    rest = args[i + 1 :]
    if subcmd != "show":
        return []
    out: list[str] = []
    for tok in rest:
        if tok.startswith("-") or ":" not in tok:
            continue
        _, _, rel_part = tok.partition(":")
        if not rel_part:
            continue
        # `git show <rev>:<repo-rel-path>` resolves against repo root first, then git_cwd.
        canon = registry.canonicalize(rel_part, registry.workspace_root) or registry.canonicalize(rel_part, git_cwd)
        if canon:
            out.append(canon)
    return out


def _parse_script_inline(cmd_name: str, args: list[str]) -> list[str]:
    """Extract read-mode paths from `python3 -c ...` or `node -e ...` one-liners."""
    flag = "-c" if cmd_name.startswith("python") else "-e"
    code = None
    for i, tok in enumerate(args):
        if tok == flag and i + 1 < len(args):
            code = args[i + 1]
            break
    if not code:
        return []
    candidates: list[str] = []
    if cmd_name.startswith("python"):
        for m in _PY_OPEN_RE.finditer(code):
            mode = (m.group("mode") or "r").lower()
            if any(ch in mode for ch in ("w", "a", "x", "+")):
                continue
            candidates.append(m.group("path"))
        for m in _PY_PATH_READ_RE.finditer(code):
            candidates.append(m.group("path"))
    else:
        for m in _NODE_READ_RE.finditer(code):
            candidates.append(m.group("path"))
    return candidates


def _eval_shell_command(cmd: str, start_cwd: str, registry: ManagedDocRegistry, depth: int = 0) -> list[str]:
    """Recursively evaluate POSIX shell command segments and return canonical managed-doc reads."""
    if depth > 3 or not cmd.strip():
        return []
    tokens = _tokenize_shell(cmd)
    segments = _split_segments(tokens)
    cwd = posixpath.normpath(start_cwd)
    found: list[str] = []

    for seg in segments:
        clean, stdin_paths = _extract_redirections(seg)
        # Strip leading environment variable assignments and transparent wrappers.
        idx = 0
        while idx < len(clean):
            tok = clean[idx]
            if _ENV_ASSIGN_RE.match(tok):
                idx += 1
                continue
            base = os.path.basename(tok)
            if base in _WRAPPER_CMDS:
                idx += 1
                continue
            break
        if idx >= len(clean):
            continue

        cmd_name = os.path.basename(clean[idx])
        args = clean[idx + 1 :]

        # Track working directory transitions across chained segments.
        if cmd_name in ("cd", "pushd"):
            target = next((a for a in args if not a.startswith("-")), registry.fake_home)
            if target.startswith("~/"):
                target = posixpath.join(registry.fake_home, target[2:])
            if target.startswith("/"):
                cwd = posixpath.normpath(target)
            elif target != "-":
                cwd = posixpath.normpath(posixpath.join(cwd, target))
            continue

        # Subshell wrappers: `sh -c "..."`, `bash -lc "..."`.
        if cmd_name in ("sh", "bash", "zsh"):
            for i, a in enumerate(args):
                if a in ("-c", "-lc", "-cl") and i + 1 < len(args):
                    found.extend(_eval_shell_command(args[i + 1], cwd, registry, depth + 1))
                    break
            continue

        # Stdin redirections (`wc -l < docs/architecture.md`) read the redirected file.
        for sp in stdin_paths:
            canon = registry.canonicalize(sp, cwd)
            if canon:
                found.append(canon)

        raw_candidates: list[str] = []
        if cmd_name in _SIMPLE_READ_CMDS:
            raw_candidates = _parse_simple_read(cmd_name, args)
        elif cmd_name == "sed":
            raw_candidates = _parse_sed(args)
        elif cmd_name in _SEARCH_CMDS:
            raw_candidates = _parse_search(args)
        elif cmd_name in ("awk", "gawk", "mawk"):
            raw_candidates = _parse_awk(args)
        elif cmd_name == "git":
            found.extend(_parse_git(args, cwd, registry))
            continue
        elif cmd_name in ("python", "python3", "node"):
            raw_candidates = _parse_script_inline(cmd_name, args)
        else:
            # Write/mutation/metadata commands (`echo`, `rm`, `mv`, `cp`, `tee`, `ls`, `touch`, etc.)
            continue

        for cand in raw_candidates:
            canon = registry.canonicalize(cand, cwd)
            if canon:
                found.append(canon)

    return found


def extract_v2_shell_ast(event: dict, registry: ManagedDocRegistry) -> list[ReadHit]:
    """V2: POSIX shell tokenizer (`shlex`) + command-segment AST parser."""
    direct = _extract_direct_tool(event, registry)
    if direct is not None:
        return direct
    cmd = _extract_shell_command(event.get("args") or {})
    if not cmd:
        return []
    cwd = _effective_cwd(event, registry)
    found = _eval_shell_command(cmd, cwd, registry)
    return _build_hits(event, found, "shell")


# ---------------------------------------------------------------------------
# V3: Hybrid Allowlist Substring + Coarse Non-Write Command Filter
# ---------------------------------------------------------------------------

_V3_WRITE_FILTER_RE = re.compile(
    r"(?:>>?|\bsed\s+(?:-[A-Za-z]*i|--in-place)|\b(?:rm|mv|cp|tee|touch|echo|printf)\b|\bgit\s+(?:rm|commit|add)\b|['\"][wax+]['\"])"
)


def extract_v3_hybrid_allowlist(event: dict, registry: ManagedDocRegistry) -> list[ReadHit]:
    """V3: Substring match against registered managed doc paths + coarse write filter.

    Fast and resilient to spaces in full paths, but suffers from:
    - False negatives on mixed read+write commands (`cat doc.md > /tmp/out`),
    - False negatives on `cd subdir && cat ../doc.md` relative traversals,
    - False positives on metadata/search-pattern mentions (`ls doc.md`, `rg "doc.md" src/`).
    """
    direct = _extract_direct_tool(event, registry)
    if direct is not None:
        return direct
    cmd = _extract_shell_command(event.get("args") or {})
    if not cmd or _V3_WRITE_FILTER_RE.search(cmd):
        return []
    normalized_cmd = cmd.replace("\\ ", " ")
    cwd = _effective_cwd(event, registry)
    found: list[str] = []
    for doc in sorted(registry.managed_docs):
        if doc in normalized_cmd:
            found.append(doc)
            continue
        # Also check relative suffix from current cwd (e.g., cwd=/workspace/project -> local-dev/foo.md)
        root = registry.workspace_root.rstrip("/")
        if cwd.startswith(root + "/"):
            cwd_rel = cwd[len(root) + 1 :] + "/"
            if doc.startswith(cwd_rel):
                sub = doc[len(cwd_rel) :]
                if sub in normalized_cmd:
                    found.append(doc)
    return _build_hits(event, found, "shell")


PIPELINES: dict[str, Callable[[dict, ManagedDocRegistry], list[ReadHit]]] = {
    "V1_regex": extract_v1_regex,
    "V2_shell_ast": extract_v2_shell_ast,
    "V3_hybrid_allowlist": extract_v3_hybrid_allowlist,
}
