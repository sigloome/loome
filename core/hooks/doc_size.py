"""Markdown size budgets: one implementation for the commit check and the post-edit hook.

Usage:
  doc_size.py check [--config FILE] [--staged | FILE...]
      no file arguments: every tracked *.md file; --staged: the staged content of staged *.md
      files; FILE...: paths relative to the current directory, or absolute.
      Exit 0 ok or warnings only, 1 a block rule was exceeded, 2 usage error.
  doc_size.py hook [--config FILE]
      post_tool_use hook: the host's hook JSON on stdin; checks the file in tool_input.file_path.
      Exit 2 with the overrun and a hint on stderr (the host shows it to the agent), else 0.

Config (doc-budget.conf): one rule per line, first matching rule wins; '#' starts a comment.
  <mode> <max_lines> <max_chars> <max_bytes> <pattern>
  mode: block | warn | skip; limits: 0 means unlimited, chars are UTF-8 characters;
  pattern: shell case pattern on the repo-relative path ('*' also matches '/').
Without --config the budget is doc-budget.conf in the project config (the central place's
.loome/projects/<slug>/config/, else <repo>/.loome/config/); without one, nothing
is checked. A relative --config resolves against
the repository root.

Replaces the workspace's check-doc-size.sh, claude-post-edit-hook.sh and the bot's
doc_size_hook.py, which repeated the same rules. The hook needs no git: when git cannot
read the repository (a sandbox), the root comes from the hook input's cwd.
"""

from __future__ import annotations

import fnmatch
import json
import os
import subprocess
import sys
from pathlib import Path

CONFIG_NAME = "doc-budget.conf"
SPLIT_HINT = "doc-size: split the BLOCK files as described in the documentation guide (section on splitting)."
HOOK_HINTS = {
    True: "Over a BLOCK budget: the commit will fail. Split it per the documentation guide now.",
    False: ("Over a WARN budget: split it per the documentation guide when it fits the current task, "
            "or note it as a follow-up."),
}


class UsageError(Exception):
    pass


def git(cwd, *args) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), "-c", "core.quotePath=false", *args],
                          capture_output=True)


def repo_root(path) -> Path | None:
    proc = git(path, "rev-parse", "--show-toplevel")
    if proc.returncode != 0:
        return None
    return Path(os.path.realpath(proc.stdout.decode().strip()))


def parse_rules(text: str) -> list[tuple]:
    rules = []
    for line in text.splitlines():
        fields = line.split()
        if not fields or fields[0].startswith("#") or len(fields) < 5:
            continue
        mode, pattern = fields[0], fields[4]
        # A limit that is not a number never reports, as in the shell original (test -gt fails).
        limits = [int(x) if x.isdigit() else 0 for x in fields[1:4]]
        rules.append((mode, *limits, pattern))
    return rules


def rule_for(rules: list[tuple], rel: str) -> tuple:
    """(mode, max lines, max chars, max bytes) of the first matching rule; "skip" without one."""
    for mode, lines, chars, size, pattern in rules:
        # Shell case patterns: '*' also matches '/', as with fnmatch.
        if fnmatch.fnmatchcase(rel, pattern):
            return mode, lines, chars, size
    return "skip", 0, 0, 0


def measure(data: bytes) -> tuple[int, int, int]:
    """(lines, chars, bytes) as `wc -l`, `wc -m` (UTF-8) and `wc -c` count them."""
    return data.count(b"\n"), len(data.decode("utf-8", "replace")), len(data)


def verdict(rules, rel: str, data: bytes) -> tuple[str | None, bool]:
    """(overrun message or None, whether a block rule was exceeded)."""
    mode, max_l, max_c, max_b = rule_for(rules, rel)
    if mode == "skip":
        return None, False
    lines, chars, size = measure(data)
    if not any(limit > 0 and value > limit
               for value, limit in ((lines, max_l), (chars, max_c), (size, max_b))):
        return None, False
    block = mode == "block"
    return (f"doc-size: {'BLOCK' if block else 'WARN'} {rel}: {lines} lines, {chars} chars, "
            f"{size} bytes (limit {max_l}/{max_c}/{max_b}; 0 = none)"), block


def find_config(root: Path, given: str | None) -> Path | None:
    if given:
        path = Path(given).expanduser()
        return path if path.is_absolute() else root / path
    # Only the repository's own budget: budgets are per project, and a repo without one
    # (e.g. a repository the user does not control) is not checked.
    install = Path(__file__).resolve().parents[2]
    config_dir = root / ".loome/config"
    try:
        sys.path.insert(0, str(install / "install"))
        from loome_install import projectcfg  # noqa: PLC0415
        found = projectcfg.project_config(root, install, mapped=False)
        if found is not None:
            config_dir = found.config_dir
    except Exception as exc:  # noqa: BLE001 - no resolver: the repo's own config, unless central
        try:
            recorded = bool(json.loads((install / "local" / "environment.json").read_text(
                encoding="utf-8")).get("central_dir"))
        except Exception:  # noqa: BLE001
            recorded = False
        if recorded:
            print(f"doc-size: cannot resolve the project config ({exc}); a central place is "
                  "recorded, so no local copy is used", file=sys.stderr)
            return None
    finally:
        sys.path.pop(0)
    candidate = config_dir / CONFIG_NAME
    return candidate if candidate.is_file() else None


def rel_in(root: Path, path: str) -> str | None:
    real = os.path.realpath(path)
    prefix = str(root) + os.sep
    return real[len(prefix):] if real.startswith(prefix) else None


def check_files(root: Path, rules, files: list[str], staged: bool, read=None) -> int:
    """Report overruns of repo-relative files on stderr; 1 if any block rule was exceeded."""
    status = 0
    for rel in files:
        if not rel:
            continue
        if read:
            data = read(rel)
        elif staged:
            proc = git(root, "show", f":{rel}")
            if proc.returncode != 0:
                continue
            data = proc.stdout
        else:
            path = root / rel
            if not path.is_file():
                continue
            data = path.read_bytes()
        message, block = verdict(rules, rel, data)
        if message:
            print(message, file=sys.stderr)
            status = 1 if block else status
    if status:
        print(SPLIT_HINT, file=sys.stderr)
    return status


def git_md_files(root: Path, *args: str) -> list[str]:
    proc = git(root, *args, "--", "*.md")
    return proc.stdout.decode("utf-8", "replace").splitlines() if proc.returncode == 0 else []


def staged_md(root: Path) -> list[str]:
    return git_md_files(root, "diff", "--cached", "--name-only", "--diff-filter=ACMR")


def cmd_check(args: list[str]) -> int:
    config, staged, files = None, False, []
    while args:
        a = args.pop(0)
        if a == "--config":
            if not args:
                raise UsageError("--config needs a value")
            config = args.pop(0)
        elif a == "--staged":
            staged = True
        elif a == "--":
            files += args
            args = []
        elif a.startswith("-"):
            raise UsageError(f"unknown option {a}")
        else:
            files = [a, *args]
            args = []
    root = repo_root(Path.cwd())
    if root is None:
        raise UsageError("not in a git repository")
    if config and not os.path.isabs(os.path.expanduser(config)):
        # Same as the workspace script: a relative --config is relative to the current directory.
        config = os.path.join(os.getcwd(), config)
    path = find_config(root, config)
    if path is None:
        return 0
    if not path.is_file():
        raise UsageError(f"config not found: {path}")
    rules = parse_rules(path.read_text(encoding="utf-8"))
    if files:
        rels = []
        for f in files:
            if not os.path.isfile(f):
                print(f"doc-size: no such file: {f}", file=sys.stderr)
                continue
            rel = rel_in(root, f)
            if rel is None:
                print(f"doc-size: outside repository: {f}", file=sys.stderr)
                continue
            rels.append(rel)
        return check_files(root, rules, rels, staged=staged)
    if staged:
        return check_files(root, rules, staged_md(root), staged=True)
    return check_files(root, rules, git_md_files(root, "ls-files"), staged=False)


def cmd_hook(args: list[str]) -> int:
    config = args[1] if len(args) >= 2 and args[0] == "--config" else None
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    if not isinstance(event, dict):
        return 0
    path = (event.get("tool_input") or {}).get("file_path") if isinstance(
        event.get("tool_input"), dict) else None
    if not isinstance(path, str) or not path.endswith(".md") or not os.path.isfile(path):
        return 0
    root = repo_root(Path(path).parent)
    if root is None:
        # git cannot read the repository (e.g. inside a sandbox): use the hook input's cwd.
        cwd = event.get("cwd")
        if not isinstance(cwd, str):
            return 0
        root = Path(os.path.realpath(cwd))
    rel = rel_in(root, path)
    cfg = find_config(root, config)
    if rel is None or cfg is None or not cfg.is_file():
        return 0
    try:
        rules = parse_rules(cfg.read_text(encoding="utf-8"))
        message, block = verdict(rules, rel, Path(os.path.realpath(path)).read_bytes())
    except (OSError, ValueError):
        return 0
    if not message:
        return 0
    lines = [message, SPLIT_HINT] if block else [message]
    print("\n".join([*lines, HOOK_HINTS[block]]), file=sys.stderr)
    return 2


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("check", "hook"):
        print("usage: doc_size.py check [--config FILE] [--staged | FILE...] | hook [--config FILE]",
              file=sys.stderr)
        return 2
    try:
        return cmd_check(argv[1:]) if argv[0] == "check" else cmd_hook(argv[1:])
    except UsageError as exc:
        print(f"doc-size: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    import hook_timing

    sys.exit(hook_timing.run("doc_size", main, sys.argv[1:], read_stdin=sys.argv[1:2] == ["hook"]))
