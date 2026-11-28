"""Per-side-effect retention modes (commit / strip / ignore) in a project clone.

Design: docs/decisions.md "2026-11-28 (retention modes: declaration and enforcement)";
moved here from the dev/research/config_layers prototype for `loome restore`.

  loome.py retention apply --repo <clone>     write the clone-local pointers
  loome.py retention check --repo <clone>     list what would leak into a commit
  loome.py retention-clean [path]             the git clean filter (stdin -> stdout)

The project's modes come from `retention` in its committed .loome/config/loome.json.
Standard library only. Every pointer this writes is clone-local, except `ignore` lines in
.gitignore, which are written only in repos that have a committed .loome/config/.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from pathlib import Path

from .common import LoomeError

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
LINE = re.compile(r"^.*" + re.escape(MARK) + r"$\n?", re.M)
BEGIN, END = "# loome begin", "# loome end"


def git(repo: Path, *args: str, check: bool = True) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise LoomeError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout


def controlled(repo: Path) -> bool:
    """A repo counts as controlled only when it has a committed .loome/config/."""
    return bool(git(repo, "ls-files", ".loome/config", check=False).strip())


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
    return set(filter(None, git(repo, "ls-files", "-z").split("\0")))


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
    hp = git(repo, "config", "--get", "core.hooksPath", check=False).strip()
    if not hp or ".loome/" in hp or Path(hp).is_absolute():
        return []
    d = Path(hp)
    cands = [d / "pre-commit"] + ([d.parent / "pre-commit"] if d.name == "_" else [])
    known = tracked(repo)
    return [str(c) for c in cands if str(c) in known]


# Hook managers whose config loome cannot edit safely without a YAML parser: (file, manager, how to add).
# loome only names them so the user can add the line by hand (it must never be committed).
MANUAL_MANAGERS = (
    ("lefthook.yml", "lefthook", "under `pre-commit: commands:` add `loome: {{run: {cmd}}}`"),
    ("lefthook.yaml", "lefthook", "under `pre-commit: commands:` add `loome: {{run: {cmd}}}`"),
    (".pre-commit-config.yaml", "pre-commit",
     "add a `repo: local` hook with `entry: {cmd}`, `language: system`, `always_run: true`"),
)


def manual_hook_managers(repo: Path, doctor_cmd: str | None) -> list[str]:
    """NOTE texts for tracked hook-manager configs loome does not merge into."""
    if not doctor_cmd:
        return []
    known = tracked(repo)
    return [f"{rel} is this repo's {name} config; loome's check is not merged into it. "
            f"To run it while working, {how.format(cmd=doctor_cmd)} in your working tree and "
            "do not commit that change"
            for rel, name, how in MANUAL_MANAGERS if rel in known]


def doctor_command(root: Path) -> str:
    """The command a hook line runs: the retention check of the repo, staged items only, so an
    item committed earlier (doctor's to report) never stalls later commits."""
    return f"python3 -B {shlex.quote(str(root / 'install' / 'loome.py'))} retention check --staged --repo ."


def blocking(problems: list[str]) -> list[str]:
    """The retention problems that stop a commit: a staged strip/ignore file, loome content left in."""
    return [p for p in problems if " is staged but its mode is " in p or "still contains loome content" in p]


def fragments(kind: str, repo: Path) -> list[str]:
    if kind == "hook-lines":
        return hook_manager_files(repo)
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
    hooks = hook_manager_files(repo)
    for f in hooks:
        merge_hook_line(repo, f, doctor_cmd if modes.get("hook-lines") == "strip" else None)
    refresh_stat(repo, hooks)
    if not doctor_cmd:
        hooks = []
    return {"strip": excl, "filtered": [a.split()[0] for a in attrs], "ignore": ignore, "hook_lines": hooks,
            "notes": manual_hook_managers(repo, doctor_cmd) if modes.get("hook-lines") == "strip" else []}


def check(repo: Path, modes: dict, host_files=()) -> list[str]:
    """Problems: forbidden paths staged or committed, loome fragments staged, missing pointers."""
    repo = repo.resolve()
    problems = []
    staged = set(filter(None, git(repo, "diff", "--cached", "--name-only", "-z").split("\0")))
    committed = set(filter(None, git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD", check=False).split("\0")))
    for kind, mode in modes.items():
        if mode == "commit":
            continue
        for p in _paths(kind, host_files):
            probe = p + "x" if p.endswith("/") else p
            if subprocess.run(["git", "-C", str(repo), "check-ignore", "-q", "--no-index", probe]).returncode != 0:
                problems.append(f"{kind}: {p} is not ignored (run apply)")
            for f in sorted(x for x in staged | committed if x == p or (p.endswith("/") and x.startswith(p))):
                where = "staged" if f in staged else "already committed"
                problems.append(f"{kind}: {f} is {where} but its mode is {mode}")
        if mode != "strip":
            continue
        for f in fragments(kind, repo):
            if not git(repo, "check-attr", "filter", "--", f).strip().endswith("filter: loome"):
                problems.append(f"{kind}: {f} has no loome filter attribute (run apply)")
            blob = subprocess.run(["git", "-C", str(repo), "show", f":{f}"], capture_output=True, text=True).stdout
            if clean(blob, f) != blob:
                problems.append(f"{kind}: staged {f} still contains loome content")
    if not git(repo, "config", "--get", "filter.loome.clean", check=False).strip():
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
    refresh_stat(repo, hooks)


def filter_command(root: Path) -> str:
    """The clean-filter command of an install (git appends ` %f`)."""
    return (f"python3 -B {shlex.quote(str(root / 'install' / 'loome.py'))} retention-clean")


def project_modes(repo: Path, override: dict | None = None) -> dict:
    """Final modes for a clone: its committed config's `retention`, then lower-only overrides."""
    cfg = repo / ".loome" / "config" / "loome.json"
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
