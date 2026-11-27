#!/usr/bin/env python3
"""Research prototype: per-side-effect retention modes (commit / strip / ignore).

Design: workspace local/research/harness-agnostic-core/C-config-layers.md §4.6, and loome
docs/decisions.md "2026-11-28 (retention modes: declaration and enforcement)".

  retention.py apply --repo <clone> [--config <loome.json>] [--override <json>] [--doctor-cmd <cmd>]
  retention.py check --repo <clone> [--config <loome.json>] [--override <json>]
  retention.py clean            # git clean filter: stdin -> stdout without loome blocks/lines

Standard library only. Every pointer this writes is clone-local, except `ignore` lines in
.gitignore, which are written only in repos that have a committed .loome/config/.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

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
    "host-files": {"paths": [".mcp.json", ".codex/config.toml", ".claude/settings.local.json"],
                   "default": "ignore", "allowed": ("ignore", "strip")},
    "agents-block": {"fragment": "AGENTS.md", "default": "commit", "allowed": ("commit", "strip")},
    "hook-lines": {"default": "strip", "allowed": ("strip",)},
}

BLOCK = re.compile(r"\n<!-- loome -->\n.*?\n<!-- /loome -->\n", re.S)
LINE = re.compile(r"^.*# loome\n?", re.M)
BEGIN, END = "# loome begin", "# loome end"


def git(repo: Path, *args: str, check: bool = True) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise SystemExit(f"git {' '.join(args)}: {r.stderr.strip()}")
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


def clean(text: str) -> str:
    return LINE.sub("", BLOCK.sub("", text))


def refresh_stat(repo: Path, paths: list[str]) -> None:
    """Clear the 'modified' status that git shows after loome writes a filtered fragment.

    The file size changes, so `git status` reports it as modified even though the cleaned
    content equals the index (`git diff` is empty). Re-adding stores the same blob and
    updates the stat. Only files whose cleaned content equals the index are touched, so
    the user's own unstaged edits are never staged.
    """
    for p in paths:
        if subprocess.run(["git", "-C", str(repo), "diff", "--quiet", "--", p]).returncode == 0:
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
                raise SystemExit(f"{kind}: mode {want!r} not allowed (allowed: {', '.join(d['allowed'])})")
            if d.get("locked") or (d.get("required") and not is_project):
                continue
            if is_project or RANK[want] <= RANK[mode]:
                mode = want
        if not is_controlled:
            mode = "strip"  # never touch tracked files in repos the user doesn't control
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
    tracked = set(git(repo, "ls-files").split())
    return [str(c) for c in cands if str(c) in tracked]


def fragments(kind: str, repo: Path) -> list[str]:
    if kind == "hook-lines":
        return hook_manager_files(repo)
    f = KINDS[kind].get("fragment")
    return [f] if f else []


def merge_hook_line(repo: Path, rel: str, command: str) -> None:
    """Add one `# loome`-marked line at the end of a hook file (idempotent)."""
    p = repo / rel
    text = p.read_text()
    rest = LINE.sub("", text)
    new = rest + ("" if not rest or rest.endswith("\n") else "\n") + f"{command} # loome\n"
    if new != text:
        p.write_text(new)


def _marked(text: str, lines: list[str]) -> str:
    """Replace the loome-marked section of a clone-local info file."""
    text = re.sub(rf"(?:^|\n){re.escape(BEGIN)}\n.*?{re.escape(END)}\n?", "\n", text, flags=re.S).strip("\n")
    parts = [text] if text else []
    if lines:
        parts.append("\n".join([BEGIN, *lines, END]))
    return "\n".join(parts) + "\n" if parts else ""


def apply(repo: Path, modes: dict, filter_cmd: str, doctor_cmd: str | None = None) -> dict:
    """Write the pointers for the final modes. Stateless: old loome entries are removed first."""
    repo = repo.resolve()
    common = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    excl, attrs, ignore = [], [], []
    for kind, mode in modes.items():
        d = KINDS[kind]
        if mode == "strip":
            excl += d.get("paths", [])
            attrs += [f"{f} filter=loome" for f in fragments(kind, repo)]
        elif mode == "ignore":
            ignore += d.get("paths", [])
    info = common / "info"
    info.mkdir(exist_ok=True)
    for name, lines in (("exclude", ["/" + p for p in excl]), ("attributes", attrs)):
        f = info / name
        f.write_text(_marked(f.read_text() if f.exists() else "", lines))
    git(repo, "config", "filter.loome.clean", filter_cmd)
    git(repo, "config", "filter.loome.smudge", "cat")
    git(repo, "config", "filter.loome.required", "true")
    if controlled(repo):
        gi = repo / ".gitignore"
        old = gi.read_text().splitlines() if gi.exists() else []
        new = [ln for ln in old if not ln.endswith(" # loome")] + [f"/{p} # loome" for p in ignore]
        if new != old:
            gi.write_text("\n".join(new) + "\n" if new else "")
    hooks = []
    if doctor_cmd and modes.get("hook-lines") == "strip":
        for f in hook_manager_files(repo):
            merge_hook_line(repo, f, doctor_cmd)
            hooks.append(f)
        refresh_stat(repo, hooks)
    return {"strip": excl, "filtered": [a.split()[0] for a in attrs], "ignore": ignore, "hook_lines": hooks}


def check(repo: Path, modes: dict) -> list[str]:
    """Problems: forbidden paths staged or committed, loome fragments staged, missing pointers."""
    repo = repo.resolve()
    problems = []
    staged = set(git(repo, "diff", "--cached", "--name-only").split())
    committed = set(git(repo, "ls-tree", "-r", "--name-only", "HEAD", check=False).split())
    for kind, mode in modes.items():
        if mode == "commit":
            continue
        for p in KINDS[kind].get("paths", []):
            for f in sorted(x for x in staged | committed if x == p or (p.endswith("/") and x.startswith(p))):
                where = "staged" if f in staged else "already committed"
                problems.append(f"{kind}: {f} is {where} but its mode is {mode}")
        if mode != "strip":
            continue
        for f in fragments(kind, repo):
            if not git(repo, "check-attr", "filter", "--", f).strip().endswith("filter: loome"):
                problems.append(f"{kind}: {f} has no loome filter attribute (run apply)")
            blob = subprocess.run(["git", "-C", str(repo), "show", f":{f}"], capture_output=True, text=True).stdout
            if BLOCK.search(blob) or LINE.search(blob):
                problems.append(f"{kind}: staged {f} still contains loome content")
    if not git(repo, "config", "--get", "filter.loome.clean", check=False).strip():
        problems.append("filter.loome.clean is not configured (run apply)")
    return problems


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("clean")
    for c in ("apply", "check"):
        p = sub.add_parser(c)
        p.add_argument("--repo", type=Path, required=True)
        p.add_argument("--config", type=Path, help="project .loome/config/loome.json")
        p.add_argument("--override", help="person/machine overrides as JSON")
        if c == "apply":
            p.add_argument("--doctor-cmd", help="command merged into the repo's own pre-commit as a strip line")
    a = ap.parse_args()
    if a.cmd == "clean":
        sys.stdout.write(clean(sys.stdin.read()))
        return
    project = json.loads(a.config.read_text()).get("retention", {}) if a.config and a.config.is_file() else {}
    modes = resolve(project, json.loads(a.override) if a.override else {}, controlled(a.repo))
    if a.cmd == "apply":
        res = apply(a.repo, modes, f"{sys.executable} {Path(__file__).resolve()} clean", a.doctor_cmd)
        json.dump({"modes": modes, **res}, sys.stdout, indent=1)
    else:
        problems = check(a.repo, modes)
        json.dump({"modes": modes, "problems": problems}, sys.stdout, indent=1)
        print()
        sys.exit(1 if problems else 0)
    print()


if __name__ == "__main__":
    main()
