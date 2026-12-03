"""Per-side-effect retention modes (commit / strip / ignore) in a project clone.

Design: docs/decisions.md "2026-11-28 (retention modes: declaration and enforcement)";
moved here from the dev/research/config_layers prototype for `loome restore`.

  loome.py retention apply --repo <clone>     write the clone-local pointers
  loome.py retention check --repo <clone>     list what would leak into a commit
  loome.py retention-clean [path]             the git clean filter (stdin -> stdout)

The project's modes come from `retention` in its loome.json (projectcfg: the central place, else
the committed .loome/config/).
Standard library only. Every pointer this writes is clone-local, except `ignore` lines in
.gitignore, which are written only in repos that have a committed .loome/config/.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from pathlib import Path

from . import projectcfg
from .common import SAFE_GIT_CONFIG, LoomeError

MODES = ("commit", "strip", "ignore")
# How much of the side effect stays in the repo. Person/machine overrides may only lower it.
RANK = {"commit": 2, "ignore": 1, "strip": 0}

# Side-effect kinds: whole paths, or a fragment (block or marked line) inside a tracked file.
KINDS = {
    "install": {"paths": [".loome/install/", ".loome/core/", ".loome/adapters/", ".loome/practices/",
                          ".loome/profiles/", ".loome/install-ledger.json"],
                "default": "commit", "allowed": MODES},
    "config": {"paths": [".loome/config/"], "default": "commit", "allowed": ("commit",), "required": True},
    "records": {"paths": [".loome/local/"], "default": "ignore", "allowed": ("ignore", "strip"), "locked": True},
    # Paths come from the caller (the adapters' generated per-clone host files), so no tool is named here.
    "host-files": {"paths": [], "default": "ignore", "allowed": ("ignore", "strip")},
    "agents-block": {"fragment": "AGENTS.md", "default": "commit", "allowed": ("commit", "strip")},
    "hook-lines": {"default": "strip", "allowed": ("strip",)},
}

# Same shape install's agents-md pointer writes (pointers.BLOCK_RE), plus the line break before it.
BLOCK = re.compile(r"(?:\r?\n)?^<!-- loome -->\r?\n.*?^<!-- /loome -->(?:\r?\n|\Z)", re.M | re.S)
# A loome line ends with exactly " # loome" (space, marker, end of line). Only used for non-Markdown
# files, so headings such as "# loome usage" in AGENTS.md are never touched.
MARK = " # loome"
LINE = re.compile(r"^.*" + re.escape(MARK) + r"(?:\r?\n|\Z)", re.M)
BEGIN, END = "# loome begin", "# loome end"


def git(repo: Path, *args: str, check: bool = True) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise LoomeError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout


def safe_git(repo: Path, *args: str, check: bool = True) -> str:
    """Read-only git without obeying repo-local fsmonitor, hooksPath, diff.external or pager."""
    return git(repo, *SAFE_GIT_CONFIG, *args, check=check)


def controlled(repo: Path) -> bool:
    """A repo counts as controlled only when it has a committed .loome/config/ or its project's
    config sits in the central place."""
    return (bool(safe_git(repo, "ls-files", ".loome/config", check=False).strip())
            or getattr(projectcfg.project_config(repo, mapped=False), "central", False))


def inject_block(text: str, body: str) -> str:
    """Append the loome block in exactly the shape the clean filter removes."""
    text = BLOCK.sub("", text)
    if text and not text.endswith("\n"):
        text += "\n"
    return text + "\n<!-- loome -->\n" + body.rstrip("\n") + "\n<!-- /loome -->\n"


def clean(text: str, path: str = "") -> str:
    """Remove loome content: the HTML-comment block in Markdown, marked lines elsewhere."""
    if path.endswith(".md"):
        return BLOCK.sub("", text)
    return LINE.sub("", text)


def tracked(repo: Path) -> set[str]:
    return set(filter(None, safe_git(repo, "ls-files", "-z").split("\0")))


def refresh_stat(repo: Path, paths: list[str]) -> None:
    """Clear the 'modified' status that git shows after loome writes a filtered fragment.

    The file size changes, so `git status` reports it as modified even though the cleaned
    content equals the index (`git diff` is empty). Re-adding stores the same blob and
    updates the stat. Only files whose cleaned content equals the index are touched, so
    the user's own unstaged edits are never staged.
    """
    known = tracked(repo)
    for p in paths:
        # Untracked files would show "no diff" too; never stage them.
        if p in known and subprocess.run(["git", "-C", str(repo), "diff", "--quiet", "--", p]).returncode == 0:
            git(repo, "add", "--", p)


def place_block(repo: Path, rel: str, body: str) -> None:
    """Inject or replace the loome block in a tracked file, then refresh its stat."""
    p = repo / rel
    p.write_text(inject_block(p.read_text() if p.exists() else "", body))
    refresh_stat(repo, [rel])


def resolve(project: dict | None, override: dict | None, is_controlled: bool) -> dict:
    """Final mode per kind: loome default, then project (any allowed mode), then overrides (lower only)."""
    out = {}
    for kind, d in KINDS.items():
        mode = d["default"]
        for is_project, layer in ((True, project or {}), (False, override or {})):
            want = layer.get(kind)
            if want is None:
                continue
            if want not in d["allowed"]:
                raise LoomeError(f"retention {kind}: mode {want!r} not allowed (allowed: {', '.join(d['allowed'])})")
            if d.get("locked") or (d.get("required") and not is_project):
                continue
            if is_project or RANK[want] <= RANK[mode]:
                mode = want
        if not is_controlled:
            mode = "strip"  # never touch tracked files in repos the user doesn't control
        out[kind] = mode
    return out


def merge_overrides(layers: list[tuple[str, object]]) -> dict:
    """Combine person and machine `retention` layers into one override: per kind, the lowest mode wins.

    A layer must be an object of known kinds and modes those kinds allow; resolve() later ignores
    any mode that would raise retention above what the project (or loome) set.
    """
    out: dict = {}
    for label, layer in layers:
        if layer is None:
            continue
        if not isinstance(layer, dict):
            raise LoomeError(f"{label}: 'retention' must be an object")
        for kind, mode in layer.items():
            if kind not in KINDS:
                raise LoomeError(f"{label}: retention kind {kind!r} is unknown (known: {', '.join(KINDS)})")
            if mode not in KINDS[kind]["allowed"]:
                raise LoomeError(f"{label}: retention {kind}: mode {mode!r} not allowed "
                                 f"(allowed: {', '.join(KINDS[kind]['allowed'])})")
            if kind not in out or RANK[mode] < RANK[out[kind]]:
                out[kind] = mode
    return out


def hook_manager_files(repo: Path) -> list[str]:
    """Tracked pre-commit files of the repo's own hook manager.

    loome merges a `# loome` line into them while working; the clean filter strips it on commit.
    husky v9 points core.hooksPath at `.husky/_` (generated) and keeps the user's hook in `.husky/`.
    """
    # `git config --get` does not run hooks, and must read the repo's real core.hooksPath
    # (not SAFE_GIT_CONFIG's `-c core.hooksPath=/dev/null`).
    hp = git(repo, "-c", "core.fsmonitor=false", "config", "--get", "core.hooksPath", check=False).strip()
    if not hp or ".loome/" in hp or Path(hp).is_absolute():
        return []
    d = Path(hp)
    cands = [d / "pre-commit"] + ([d.parent / "pre-commit"] if d.name == "_" else [])
    known = tracked(repo)
    return [str(c) for c in cands if str(c) in known]


# YAML hook-manager configs whose working-tree copy gets `# loome`-marked check lines, stripped on commit.
YAML_MANAGERS = (
    ("lefthook.yml", "lefthook"),
    ("lefthook.yaml", "lefthook"),
    (".lefthook.yml", "lefthook"),
    (".lefthook.yaml", "lefthook"),
    (".pre-commit-config.yaml", "pre-commit"),
)

YAML_MANUAL_HINTS = {
    "lefthook": "under `pre-commit: commands:` add `loome: {{run: {cmd}}}`",
    "pre-commit": "add a `repo: local` hook with `entry: {cmd}`, `language: system`, `always_run: true`, `pass_filenames: false`",
}

_YAML_KEY_RE = re.compile(r"""^([A-Za-z0-9_.-]+|"[^"]+"|'[^']+')\s*:(?:\s+(.*)|\s*)$""")
_PRECOMMIT_LOOME_ID_RE = re.compile(
    r"""^[ \t-]*id\s*:\s*(?:"loome-retention"|'loome-retention'|loome-retention)\s*(?:#.*)?$""",
    re.M,
)


def yaml_hook_manager_files(repo: Path) -> list[tuple[str, str]]:
    """Tracked YAML hook-manager configs present in repo: list of (relpath, manager)."""
    known = tracked(repo)
    return [(rel, mgr) for rel, mgr in YAML_MANAGERS if rel in known]


def _yaml_mapping_key(line: str) -> tuple[int, str, str] | None:
    """If line is `<indent><key>:<rest>` (not a sequence item or comment), return (indent, key, rest)."""
    s = line.rstrip("\r\n")
    stripped = s.lstrip(" ")
    if not stripped or stripped.startswith("#") or stripped.startswith("-"):
        return None
    indent = len(s) - len(stripped)
    m = _YAML_KEY_RE.match(stripped)
    if not m:
        return None
    key = m.group(1).strip("\"'")
    rest = (m.group(2) or "").strip()
    if rest.startswith("#"):
        rest = ""
    return indent, key, rest


_YAML_DOC_START_RE = re.compile(r"^---(?:\s|$)")
_YAML_DOC_END_RE = re.compile(r"^\.\.\.(?:\s|$)")


def _yaml_doc_marker(s: str, marker: str) -> tuple[bool, bool]:
    """Return (is_marker, has_non_comment_tail) for `---` or `...` at column 0."""
    pat = _YAML_DOC_START_RE if marker == "---" else _YAML_DOC_END_RE
    if not pat.match(s):
        return False, False
    tail = s[len(marker):].strip()
    return True, bool(tail and not tail.startswith("#"))


def _yaml_block_end(lines: list[str], start: int, parent_indent: int,
                    *, allow_same_indent_seq: bool = False) -> int:
    """Index of the first line after the block belonging to `lines[start]`."""
    end = start + 1
    for i in range(start + 1, len(lines)):
        s = lines[i].rstrip("\r\n")
        stripped = s.lstrip(" ")
        if not stripped or stripped.startswith("#"):
            continue
        if _yaml_doc_marker(s, "---")[0] or _yaml_doc_marker(s, "...")[0]:
            return i
        indent = len(s) - len(stripped)
        if indent < parent_indent:
            return i
        if indent == parent_indent:
            if allow_same_indent_seq and (stripped == "-" or stripped.startswith("- ")):
                end = i + 1
                continue
            return i
        end = i + 1
    return end


def _yaml_doc_bounds(lines: list[str]) -> tuple[int, int, str | None]:
    """Return (content_start, content_end, error_reason) for a single-document block YAML file."""
    for ln in lines:
        s = ln.rstrip("\r\n")
        stripped = s.lstrip(" \t")
        if stripped and not stripped.startswith("#") and "\t" in s[: len(s) - len(stripped)]:
            return 0, 0, "uses tab indentation"
    start = 0
    for i, ln in enumerate(lines):
        s = ln.rstrip("\r\n")
        stripped = s.lstrip(" ")
        if not stripped or stripped.startswith("#"):
            if not ln.endswith("\n"):
                break
            start = i + 1
            continue
        is_start, has_tail = _yaml_doc_marker(s, "---")
        if is_start:
            if has_tail:
                return 0, 0, "document marker has inline value"
            if not ln.endswith("\n"):
                return 0, 0, "document marker has no trailing newline"
            start = i + 1
        break
    end = len(lines)
    for i in range(start, len(lines)):
        s = lines[i].rstrip("\r\n")
        if _yaml_doc_marker(s, "---")[0]:
            return 0, 0, "multi-document YAML"
        if _yaml_doc_marker(s, "...")[0]:
            for j in range(i + 1, len(lines)):
                tail = lines[j].rstrip("\r\n").lstrip(" ")
                if tail and not tail.startswith("#"):
                    return 0, 0, "multi-document YAML"
            end = i
            break
    # Top-level non-empty content must be a column-0 block mapping.
    for i in range(start, end):
        stripped = lines[i].rstrip("\r\n").lstrip(" ")
        if not stripped or stripped.startswith("#"):
            continue
        parsed = _yaml_mapping_key(lines[i])
        if parsed is None or parsed[0] != 0:
            return 0, 0, "top-level YAML is not a block mapping"
        break
    return start, end, None


def _yaml_first_child(lines: list[str], start: int, end: int) -> tuple[int, str, str] | None:
    """Return (indent, stripped, raw_line) of the first non-blank, non-comment line in [start, end)."""
    for i in range(start, end):
        s = lines[i].rstrip("\r\n")
        stripped = s.lstrip(" ")
        if not stripped or stripped.startswith("#"):
            continue
        return len(s) - len(stripped), stripped, lines[i]
    return None


def _merge_lefthook_yaml(lines: list[str], start: int, end: int, command: str,
                         eol: str) -> tuple[list[str] | None, str | None]:
    pc_idx, pc_rest = None, ""
    for i in range(start, end):
        parsed = _yaml_mapping_key(lines[i])
        if parsed and parsed[0] == 0 and parsed[1] == "pre-commit":
            pc_idx, pc_rest = i, parsed[2]
            break
    if pc_idx is None:
        block = [
            f"pre-commit:{MARK}{eol}",
            f"  commands:{MARK}{eol}",
            f"    loome:{MARK}{eol}",
            f"      run: {json.dumps(command)}{MARK}{eol}",
        ]
        return lines[:start] + block + lines[start:], None
    if pc_rest:
        return None, "pre-commit is not a block mapping"
    if not lines[pc_idx].endswith("\n"):
        return None, "pre-commit line has no trailing newline"
    pc_end = min(_yaml_block_end(lines, pc_idx, 0), end)
    first = _yaml_first_child(lines, pc_idx + 1, pc_end)
    if first is not None:
        if _yaml_mapping_key(first[2]) is None:
            return None, "pre-commit is not a block mapping"
        child_indent = first[0]
    else:
        child_indent = 2
    if child_indent <= 0:
        return None, "pre-commit block has invalid indentation"

    cmd_idx, cmd_rest = None, ""
    jobs_idx, jobs_rest = None, ""
    for i in range(pc_idx + 1, pc_end):
        s = lines[i].rstrip("\r\n")
        stripped = s.lstrip(" ")
        if stripped and not stripped.startswith("#"):
            ind = len(s) - len(stripped)
            if ind == child_indent and re.match(r"^<<\s*:", stripped):
                return None, "pre-commit uses a YAML merge key"
        parsed = _yaml_mapping_key(lines[i])
        if parsed and parsed[0] == child_indent:
            if parsed[1] == "commands":
                cmd_idx, cmd_rest = i, parsed[2]
            elif parsed[1] == "jobs":
                jobs_idx, jobs_rest = i, parsed[2]

    if cmd_idx is not None:
        if cmd_rest:
            return None, "pre-commit.commands is not a block mapping"
        if not lines[cmd_idx].endswith("\n"):
            return None, "pre-commit.commands line has no trailing newline"
        cmd_end = min(_yaml_block_end(lines, cmd_idx, child_indent), pc_end)
        c_first = _yaml_first_child(lines, cmd_idx + 1, cmd_end)
        if c_first is not None:
            if _yaml_mapping_key(c_first[2]) is None:
                return None, "pre-commit.commands is not a block mapping"
            entry_indent = c_first[0]
        else:
            entry_indent = child_indent + 2
        if entry_indent <= child_indent:
            return None, "pre-commit.commands has invalid indentation"
        for i in range(cmd_idx + 1, cmd_end):
            parsed = _yaml_mapping_key(lines[i])
            if parsed and parsed[0] == entry_indent and parsed[1] == "loome":
                return None, "already defines a 'loome' command under pre-commit.commands"
        pad1 = " " * entry_indent
        pad2 = " " * (entry_indent + 2)
        block = [
            f"{pad1}loome:{MARK}{eol}",
            f"{pad2}run: {json.dumps(command)}{MARK}{eol}",
        ]
        return lines[: cmd_idx + 1] + block + lines[cmd_idx + 1 :], None

    if jobs_idx is not None:
        if jobs_rest:
            return None, "pre-commit.jobs is not a block sequence"
        if not lines[jobs_idx].endswith("\n"):
            return None, "pre-commit.jobs line has no trailing newline"
        jobs_end = min(_yaml_block_end(lines, jobs_idx, child_indent, allow_same_indent_seq=True), pc_end)
        j_first = _yaml_first_child(lines, jobs_idx + 1, jobs_end)
        if j_first is not None:
            if not (j_first[1] == "-" or j_first[1].startswith("- ")):
                return None, "pre-commit.jobs is not a block sequence"
            item_indent = j_first[0]
        else:
            item_indent = child_indent + 2
        if re.search(r"""(?m)^[ \t-]*name\s*:\s*(?:"loome"|'loome'|loome)\s*(?:#.*)?$""",
                     "".join(lines[jobs_idx + 1 : jobs_end])):
            return None, "already defines a 'loome' job under pre-commit.jobs"
        pad = " " * item_indent
        block = [
            f"{pad}- name: loome{MARK}{eol}",
            f"{pad}  run: {json.dumps(command)}{MARK}{eol}",
        ]
        return lines[: jobs_idx + 1] + block + lines[jobs_idx + 1 :], None

    p1 = " " * child_indent
    p2 = " " * (child_indent + 2)
    p3 = " " * (child_indent + 4)
    block = [
        f"{p1}commands:{MARK}{eol}",
        f"{p2}loome:{MARK}{eol}",
        f"{p3}run: {json.dumps(command)}{MARK}{eol}",
    ]
    return lines[: pc_idx + 1] + block + lines[pc_idx + 1 :], None


def _merge_precommit_yaml(lines: list[str], start: int, end: int, command: str,
                          eol: str) -> tuple[list[str] | None, str | None]:
    if _PRECOMMIT_LOOME_ID_RE.search("".join(lines[start:end])):
        return None, "already defines a 'loome-retention' hook"
    repos_idx, repos_rest = None, ""
    for i in range(start, end):
        parsed = _yaml_mapping_key(lines[i])
        if parsed and parsed[0] == 0 and parsed[1] == "repos":
            repos_idx, repos_rest = i, parsed[2]
            break
    if repos_idx is None:
        block = [
            f"repos:{MARK}{eol}",
            f"  - repo: local{MARK}{eol}",
            f"    hooks:{MARK}{eol}",
            f"      - id: loome-retention{MARK}{eol}",
            f"        name: loome retention check{MARK}{eol}",
            f"        entry: {json.dumps(command)}{MARK}{eol}",
            f"        language: system{MARK}{eol}",
            f"        always_run: true{MARK}{eol}",
            f"        pass_filenames: false{MARK}{eol}",
            f"        stages: [pre-commit]{MARK}{eol}",
        ]
        return lines[:start] + block + lines[start:], None
    if repos_rest:
        return None, "repos is not a block sequence"
    if not lines[repos_idx].endswith("\n"):
        return None, "repos line has no trailing newline"
    repos_end = min(_yaml_block_end(lines, repos_idx, 0, allow_same_indent_seq=True), end)
    first = _yaml_first_child(lines, repos_idx + 1, repos_end)
    if first is not None:
        if not (first[1] == "-" or first[1].startswith("- ")):
            return None, "repos is not a block sequence"
        item_indent = first[0]
    else:
        item_indent = 2
    p0 = " " * item_indent
    block = [
        f"{p0}- repo: local{MARK}{eol}",
        f"{p0}  hooks:{MARK}{eol}",
        f"{p0}    - id: loome-retention{MARK}{eol}",
        f"{p0}      name: loome retention check{MARK}{eol}",
        f"{p0}      entry: {json.dumps(command)}{MARK}{eol}",
        f"{p0}      language: system{MARK}{eol}",
        f"{p0}      always_run: true{MARK}{eol}",
        f"{p0}      pass_filenames: false{MARK}{eol}",
        f"{p0}      stages: [pre-commit]{MARK}{eol}",
    ]
    return lines[: repos_idx + 1] + block + lines[repos_idx + 1 :], None


def merge_yaml_text(text: str, manager: str, command: str | None) -> tuple[str | None, str | None]:
    """Return (new_text, fallback_reason) for a lefthook or pre-commit YAML file.

    With command None, strips all `# loome` lines and returns (cleaned, None).
    When the file cannot be merged safely without rewriting user lines, returns (None, reason).
    """
    base = LINE.sub("", text)
    if command is None:
        return base, None
    eol = "\r\n" if "\r\n" in base else "\n"
    lines = base.splitlines(keepends=True)
    start, end, err = _yaml_doc_bounds(lines)
    if err:
        return None, err
    if manager == "lefthook":
        merged, err = _merge_lefthook_yaml(lines, start, end, command, eol)
    elif manager == "pre-commit":
        merged, err = _merge_precommit_yaml(lines, start, end, command, eol)
    else:
        return None, f"unknown hook manager {manager!r}"
    if err or merged is None:
        return None, err
    return "".join(merged), None


def _yaml_fallback_note(rel: str, manager: str, command: str, reason: str) -> str:
    how = YAML_MANUAL_HINTS[manager].format(cmd=command)
    return (f"{rel} is this repo's {manager} config; loome's check could not be merged "
            f"automatically ({reason}). To run it while working, {how} in your working tree "
            "and do not commit that change")


def merge_yaml_hook(repo: Path, rel: str, manager: str, command: str | None) -> tuple[bool, str | None]:
    """Set (or with command None, strip) the loome check in a YAML hook config.

    Returns (merged_active, note). When a previously merged file becomes unmergeable, any stale
    `# loome` lines are stripped first so they cannot leak into commits once the filter is removed.
    """
    p = repo / rel
    if p.is_symlink():
        return False, (_yaml_fallback_note(rel, manager, command, "is a symlink") if command else None)
    if not p.is_file():
        return False, None
    try:
        text = p.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        if command is None:
            return False, None
        reason = "not UTF-8" if isinstance(exc, UnicodeDecodeError) else f"unreadable ({exc.strerror or exc})"
        return False, _yaml_fallback_note(rel, manager, command, reason)
    new, reason = merge_yaml_text(text, manager, command)
    if reason is not None or new is None:
        cleaned = LINE.sub("", text)
        if cleaned != text:
            try:
                p.write_bytes(cleaned.encode("utf-8"))
            except OSError:
                pass
        return False, (_yaml_fallback_note(rel, manager, command, reason or "unsupported YAML") if command else None)
    if new != text:
        try:
            p.write_bytes(new.encode("utf-8"))
        except OSError as exc:
            if command is None:
                return False, None
            return False, _yaml_fallback_note(rel, manager, command, f"unwritable ({exc.strerror or exc})")
    return command is not None, None


def mergeable_yaml_hook_files(repo: Path) -> list[str]:
    """Tracked YAML hook-manager configs in repo that can be merged safely with `# loome` lines."""
    out = []
    for rel, mgr in yaml_hook_manager_files(repo):
        p = repo / rel
        if p.is_symlink() or not p.is_file():
            continue
        try:
            text = p.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        new, reason = merge_yaml_text(text, mgr, "loome-probe")
        if reason is None and new is not None:
            out.append(rel)
    return out


def doctor_command(root: Path) -> str:
    """The command a hook line runs: the retention check of the repo, staged items only, so an
    item committed earlier (doctor's to report) never stalls later commits."""
    return f"python3 -B {shlex.quote(str(root / 'install' / 'loome.py'))} retention check --staged --repo ."


def blocking(problems: list[str]) -> list[str]:
    """The retention problems that stop a commit: a staged strip/ignore file, loome content left in."""
    return [p for p in problems if " is staged but its mode is " in p or "still contains loome content" in p]


def fragments(kind: str, repo: Path) -> list[str]:
    if kind == "hook-lines":
        return hook_manager_files(repo) + mergeable_yaml_hook_files(repo)
    f = KINDS[kind].get("fragment")
    return [f] if f else []


def merge_hook_line(repo: Path, rel: str, command: str | None) -> None:
    """Set (or, with command None, remove) the one loome line in a hook file. Idempotent.

    The line goes before the first `exec`/`exit` so it actually runs.
    """
    p = repo / rel
    text = p.read_text()
    lines = LINE.sub("", text).splitlines(keepends=True)
    if command:
        # Only a top-level (unindented) exec/exit ends the script; an indented one sits inside a branch.
        at = next((i for i, ln in enumerate(lines) if re.match(r"(exec|exit)\b", ln)), len(lines))
        if at == len(lines) and lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.insert(at, f"{command}{MARK}\n")
    new = "".join(lines)
    if new != text:
        p.write_text(new)


def _marked(text: str, lines: list[str]) -> str:
    """Set (or, with no lines, cut out) the loome-marked section; every other byte stays as it is."""
    block = "\n".join([BEGIN, *lines, END]) + "\n" if lines else ""
    section = re.compile(rf"^{re.escape(BEGIN)}\n.*?^{re.escape(END)}(?:\n|$)", re.S | re.M)
    if section.search(text):
        return section.sub(lambda _m: block, text, count=1)
    if not block:
        return text
    if text and not text.endswith("\n"):
        text += "\n"
    return text + block


def _paths(kind: str, host_files) -> list[str]:
    return list(host_files) if kind == "host-files" else KINDS[kind].get("paths", [])


def apply(repo: Path, modes: dict, filter_cmd: str, doctor_cmd: str | None = None,
          host_files=()) -> dict:
    """Write the pointers for the final modes. Stateless: old loome entries are removed first."""
    repo = repo.resolve()
    common = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    excl, attrs, ignore = [], [], []
    for kind, mode in modes.items():
        d = KINDS[kind]
        if mode == "strip":
            excl += _paths(kind, host_files)
            attrs += [f"{f} filter=loome" for f in fragments(kind, repo)]
        elif mode == "ignore":
            ignore += _paths(kind, host_files)
    info = common / "info"
    info.mkdir(exist_ok=True)
    for name, lines in (("exclude", ["/" + p for p in excl]), ("attributes", attrs)):
        f = info / name
        f.write_text(_marked(f.read_text() if f.exists() else "", lines))
    git(repo, "config", "filter.loome.clean", f"{filter_cmd} %f")
    git(repo, "config", "filter.loome.smudge", "cat")
    git(repo, "config", "filter.loome.required", "true")
    if controlled(repo):
        # `#` starts a comment only at the beginning of a line, so markers go on their own lines.
        gi = repo / ".gitignore"
        old = gi.read_text() if gi.exists() else ""
        new = _marked(old, ["/" + p for p in ignore])
        if new != old:
            gi.write_text(new)
    shell_hooks = hook_manager_files(repo)
    want_cmd = doctor_cmd if modes.get("hook-lines") == "strip" else None
    for f in shell_hooks:
        merge_hook_line(repo, f, want_cmd)
    yaml_merged, yaml_touched, notes = [], [], []
    for rel, mgr in yaml_hook_manager_files(repo):
        active, note = merge_yaml_hook(repo, rel, mgr, want_cmd)
        if note is not None:
            notes.append(note)
        if active:
            yaml_merged.append(rel)
        if active or note is not None or want_cmd is None:
            yaml_touched.append(rel)
    refresh_stat(repo, shell_hooks + yaml_touched)
    hooks = (shell_hooks + yaml_merged) if want_cmd else []
    return {"strip": excl, "filtered": [a.split()[0] for a in attrs], "ignore": ignore, "hook_lines": hooks,
            "notes": notes}


def check(repo: Path, modes: dict, host_files=()) -> list[str]:
    """Problems: forbidden paths staged or committed, loome fragments staged, missing pointers."""
    repo = repo.resolve()
    problems = []
    staged = set(filter(None, safe_git(repo, "diff", "--cached", "--name-only",
                                       "--no-ext-diff", "--no-textconv", "-z").split("\0")))
    committed = set(filter(None, safe_git(repo, "ls-tree", "-r", "-z", "--name-only",
                                          "HEAD", check=False).split("\0")))
    for kind, mode in modes.items():
        if mode == "commit":
            continue
        for p in _paths(kind, host_files):
            probe = p + "x" if p.endswith("/") else p
            if subprocess.run(["git", "-C", str(repo), *SAFE_GIT_CONFIG,
                               "check-ignore", "-q", "--no-index", probe]).returncode != 0:
                problems.append(f"{kind}: {p} is not ignored (run apply)")
            for f in sorted(x for x in staged | committed if x == p or (p.endswith("/") and x.startswith(p))):
                where = "staged" if f in staged else "already committed"
                problems.append(f"{kind}: {f} is {where} but its mode is {mode}")
        if mode != "strip":
            continue
        for f in fragments(kind, repo):
            if not safe_git(repo, "check-attr", "filter", "--", f).strip().endswith("filter: loome"):
                problems.append(f"{kind}: {f} has no loome filter attribute (run apply)")
            blob = subprocess.run(["git", "-C", str(repo), *SAFE_GIT_CONFIG, "show", f":{f}"],
                                  capture_output=True, text=True).stdout
            if clean(blob, f) != blob:
                problems.append(f"{kind}: staged {f} still contains loome content")
    if not safe_git(repo, "config", "--get", "filter.loome.clean", check=False).strip():
        problems.append("filter.loome.clean is not configured (run apply)")
    return problems


def remove(repo: Path) -> None:
    """Take every retention pointer out of a clone (when the install its filter runs from goes)."""
    repo = repo.resolve()
    common = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    for name in ("exclude", "attributes"):
        f = common / "info" / name
        if f.is_file():
            f.write_text(_marked(f.read_text(), []))
    git(repo, "config", "--remove-section", "filter.loome", check=False)
    gi = repo / ".gitignore"
    if gi.is_file():
        old = gi.read_text()
        new = _marked(old, [])
        if new != old:
            if new or gi.name in tracked(repo):
                gi.write_text(new)
            else:
                gi.unlink()
    hooks = hook_manager_files(repo)
    for f in hooks:
        merge_hook_line(repo, f, None)
    yaml_hooks = [rel for rel, _mgr in yaml_hook_manager_files(repo)]
    for rel, mgr in yaml_hook_manager_files(repo):
        if (repo / rel).is_file():
            merge_yaml_hook(repo, rel, mgr, None)
    refresh_stat(repo, hooks + yaml_hooks)


def filter_command(root: Path) -> str:
    """The clean-filter command of an install (git appends ` %f`)."""
    return (f"python3 -B {shlex.quote(str(root / 'install' / 'loome.py'))} retention-clean")


def project_modes(repo: Path, override: dict | None = None) -> dict:
    """Final modes for a clone: its committed config's `retention`, then lower-only overrides."""
    found = projectcfg.project_config(repo, mapped=False)
    cfg = (found.config_dir if found else repo / ".loome" / "config") / "loome.json"
    project = {}
    if cfg.is_file():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise LoomeError(f"{cfg}: invalid JSON ({exc})") from None
        project = data.get("retention", {}) if isinstance(data, dict) else {}
        if not isinstance(project, dict):
            raise LoomeError(f"{cfg}: 'retention' must be an object")
    return resolve(project, override, controlled(repo))
