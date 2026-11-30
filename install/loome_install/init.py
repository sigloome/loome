"""loome init: set up or recover a whole loome environment in one rerun-safe command.

    python3 install/loome.py init --to DIR [--from WORKSPACE | --clone URL] [--person DIR]
                                  [--project SLUG] [--drop PATH ...] [--keep PATH ...]
                                  [--clone-repos] [--dry-run]

Steps, in order (each idempotent, so a rerun with the same input changes nothing):

1. `install --user` from this source checkout.
2. The person layer (the user's env repo): --person, else the one the last restore used, else a
   new local repo `~/code/loome-env` filled by `migrate user` from this machine's host
   settings ("first machine"; nothing is pushed). --person-skill copies a workspace skill there.
3. The project repo at DIR: kept when it is a repo, cloned from --clone, else `git init`.
4. With --from: copy the workspace's tracked files (never git-ignored ones; untracked ones only
   with --keep), leaving out what loome replaces (`plan_copy`). Copies are recorded in
   `<git dir>/loome/init-files.json`, so a rerun updates only files it wrote and nobody changed.
5. With --from: `migrate config` (connectors, permissions, doc budget, the old AGENTS.md as
   `.loome/config/rules.md`) and `.loome/config/project.json` from the workspace's
   `project/delivery/project.json` (the mapping in core/delivery-workflow/README.md).
6. Commit what init wrote, before restore: restore treats an uncommitted `.loome/config/` as a
   repo the user does not control and hides it from git.
7. With --from: the project data store (`loome data init`, then `import --from iteration-record`
   with the workspace as root, so its ignored `local/intake/` and `local/requirements/` count).
8. Business repos named in the project's repository registry: present, cloned with
   --clone-repos, or listed with their clone command.
9. `restore --env local --person <env repo> --repo DIR`; missing secrets are added by name only,
   commented out, to `~/.loome/secrets.env` for the user to fill in. Then `repos sync`, so
   sessions in the cloned business repos get the project's rules and config.
10. `doctor --user`, then a summary: PASS lines, and NEEDS YOU lines for what only the user can do.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import shlex
import stat
import subprocess
import sys
from pathlib import Path

from . import extensions, repos, retention
from .common import LoomeError, dump_json, git, home, sha256_bytes, user_scope, write_atomic

GENERATED = "loome init"
EXIT_OK, EXIT_BLOCKED, EXIT_INPUT, EXIT_NEEDS_USER = 0, 1, 2, 3
ENV_REPO_NAME = "loome-env"
REGISTRY = repos.REGISTRY

# Host entry points of the old harness. Project rules reach the repo as .loome/config/rules.md
# (migrate config); host settings are rendered by loome from .loome/config/.
HARNESS = {
    "AGENTS.md": "project rules become .loome/config/rules.md (migrate config)",
    "CLAUDE.md": "project rules become .loome/config/rules.md (migrate config)",
    ".claude": "host settings: loome renders them from .loome/config/",
    ".codex": "host settings: loome renders them from .loome/config/",
    ".agents": "host files: only skill links to copied skills are kept",
    ".mcp.json": "connectors: loome renders them from .loome/config/connectors.json",
}
KEEP_LINK_DIRS = (".claude/skills", ".agents/skills")
ENV_README = """# loome env repo

The person layer of loome: this user's own connectors, environments, skills, hooks and rules
(`loome restore --person <this repo>` lands it at `~/.loome/user/`). Keep it private: names of
secrets only, never their values. Created by `loome init` from this machine's host settings
(`loome migrate user`).
"""


def loome_skill_names(source: Path) -> set[str]:
    found = list(source.glob("core/skills/*/SKILL.md")) + list(source.glob("adapters/*/skills/*/SKILL.md"))
    return {p.parent.name for p in found}


def _ls(src: Path, *args: str) -> list[str]:
    out = []
    for rel in git(src, "ls-files", "-z", *args).stdout.split("\0"):
        if rel and ((src / rel).is_symlink() or (src / rel).is_file()):  # a deleted file is neither
            out.append(rel)
    return sorted(set(out))


def _longest(rules: dict[str, tuple[str, str]], rel: str):
    best = None
    for prefix, rule in rules.items():
        if rel == prefix or rel.startswith(prefix + "/"):
            if best is None or len(prefix) > len(best[0]):
                best = (prefix, rule)
    return best


def clean_rel(p: str, flag: str) -> str:
    """A --drop/--keep path as a normalized relative path inside the workspace."""
    norm = posixpath.normpath(p.strip())
    if not p.strip() or norm.startswith(("/", "..")) or norm == ".":
        raise LoomeError(f"{flag} {p!r}: give a path relative to the workspace root, inside it")
    return norm


def plan_copy(src: Path, loome_skills: set[str], drop=(), keep=(), person=()) -> dict:
    """What to copy from the workspace, and why each left-out path is left out.

    Copied: tracked files (their working-tree content). Untracked files that git does not ignore
    are copied only under a --keep path (they may be stray local files). Left out: the harness
    entry points (HARNESS), the source's git hooks directory (core.hooksPath; loome has its own
    hooks), skill directories named like a loome skill, a directory holding `skills/` whose
    skills are all loome's (a module loome replaces), and --drop paths. The longest matching
    path wins, so --keep beats a shorter drop. Symlinks are kept only when they still resolve
    inside the copy.
    """
    tracked = _ls(src, "--cached")
    untracked = [r for r in _ls(src, "--others", "--exclude-standard") if r not in set(tracked)]
    rules: dict[str, tuple[str, str]] = {p: ("drop", why) for p, why in HARNESS.items()}
    for d in KEEP_LINK_DIRS:
        rules[d] = ("keep", "")
    hooks = git(src, "config", "--get", "core.hooksPath", check=False).stdout.strip()
    if hooks and os.path.isabs(hooks):
        hooks = os.path.relpath(os.path.realpath(hooks), os.path.realpath(src))
    if hooks and not hooks.startswith(".."):
        rules[hooks.rstrip("/")] = ("drop", "git hooks of the old harness: loome registers its own hooks")
    files = tracked
    skills = sorted({os.path.dirname(f) for f in files
                     if os.path.basename(f) == "SKILL.md" and not (src / f).is_symlink() and os.path.dirname(f)})
    containers: dict[str, list[str]] = {}
    for d in skills:
        parent = os.path.dirname(d)
        if os.path.basename(parent) == "skills" and os.path.dirname(parent):
            containers.setdefault(os.path.dirname(parent), []).append(d)
        if os.path.basename(d) in loome_skills:
            rules[d] = ("drop", "loome ships a skill of this name")
    report = {"replaced_containers": [], "partial_containers": [], "kept_skills": [], "review": []}
    for c, ds in sorted(containers.items()):
        ours = [d for d in ds if os.path.basename(d) in loome_skills]
        if ours and len(ours) == len(ds):
            rules[c] = ("drop", "every skill in it is a loome skill")
            report["replaced_containers"].append(c)
        elif ours:
            report["partial_containers"].append(
                {"path": c, "replaced": [os.path.basename(d) for d in ours],
                 "kept": [os.path.basename(d) for d in ds if d not in ours]})
    # Siblings of a replaced module that hold no skills: loome may replace them too (rules, docs).
    for p in sorted({os.path.dirname(c) for c in report["replaced_containers"]}):
        depth = len(p.split("/"))
        for name in sorted({rel.split("/")[depth] for rel in files if rel.startswith(p + "/")
                            and len(rel.split("/")) > depth + 1}):
            sib = f"{p}/{name}"
            if sib not in containers:
                report["review"].append(sib)
    drop = [clean_rel(p, "--drop") for p in drop]
    keep = [clean_rel(p, "--keep") for p in keep]
    for p in drop:
        rules[p] = ("drop", "--drop")
    for p in keep:
        rules[p] = ("keep", "--keep")
    for p in person:  # wins over --keep: the skill lives in the env repo, not in the project
        rules[p] = ("drop", "goes to the person layer (--person-skill)")
    settled = set(drop) | set(keep)
    report["partial_containers"] = [c for c in report["partial_containers"] if c["path"] not in settled]
    report["review"] = [r for r in report["review"] if r not in settled]

    copy, left_out = [], {}
    for rel in files:
        hit = _longest(rules, rel)
        if hit and hit[1][0] == "drop":
            left_out.setdefault(hit[0], hit[1][1])
        else:
            copy.append(rel)
    kept_untracked = [r for r in untracked if any(r == k or r.startswith(k + "/") for k in keep)
                      and (_longest(rules, r) or ("", ("keep", "")))[1][0] == "keep"]
    copy += kept_untracked
    report["untracked_left_out"] = [r for r in untracked if r not in kept_untracked]
    kept = set(copy)

    def resolves(rel: str, seen: frozenset = frozenset()) -> bool:
        if rel in seen:  # a cycle of links
            return False
        target = os.readlink(src / rel)
        if os.path.isabs(target):
            return False
        dest = os.path.normpath(os.path.join(os.path.dirname(rel), target))
        if dest.startswith(".."):
            return False
        if dest in kept:
            return resolves(dest, seen | {rel}) if (src / dest).is_symlink() else True
        return any(k.startswith(dest + "/") for k in kept)

    for _ in range(len(kept) + 1):  # a link to a dropped link drops on the next pass
        dangling = [rel for rel in sorted(kept) if (src / rel).is_symlink() and not resolves(rel)]
        for rel in dangling:
            kept.discard(rel)
            left_out.setdefault(rel, "link does not resolve inside the copy")
        if not dangling:
            break
    copy = sorted(kept)
    report["kept_skills"] = sorted(os.path.basename(os.path.dirname(f)) for f in copy
                                   if os.path.basename(f) == "SKILL.md" and not (src / f).is_symlink()
                                   and os.path.dirname(f))
    linked = {os.path.basename(rel) for rel in copy if rel.startswith(".agents/skills/")}
    report["unlinked_skills"] = [s for s in report["kept_skills"] if linked and s not in linked]
    report["left_out"] = dict(sorted(left_out.items()))
    return {"copy": copy, "report": report}


def _ledger_path(target: Path) -> Path:
    gd = Path(git(target, "rev-parse", "--absolute-git-dir").stdout.strip())
    return gd / "loome" / "init-files.json"


_RETENTION_BLOCK = re.compile(rf"^{re.escape(retention.BEGIN)}\n.*?^{re.escape(retention.END)}(?:\n|$)",
                              re.S | re.M)


def _digest(path: Path) -> str:
    if path.is_symlink():
        return "-> " + os.readlink(path)
    if path.is_dir():
        return "dir"
    data = path.read_bytes()
    if path.name == ".gitignore":  # restore's marked block is loome's, not a change by the user
        data = _RETENTION_BLOCK.sub("", data.decode("utf-8", "replace")).encode("utf-8")
    return sha256_bytes(data) + (":x" if os.access(path, os.X_OK) else "")


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def copy_files(src: Path, target: Path, files: list[str], dry_run: bool) -> dict:
    """Copy with ownership: a target file is written when missing, or when it still holds what
    init wrote last time; a file changed in the target stays as it is and is listed. Nothing is
    written through a symlinked directory that leads out of the target."""
    lp = _ledger_path(target) if (target / ".git").exists() else None  # None: dry run, no repo yet
    try:
        ledger = json.loads(lp.read_text()) if lp else {}
    except (OSError, ValueError):
        ledger = {}
    owned = ledger.get("files", {}) if ledger.get("source") in (None, str(src)) else {}
    res = {"written": [], "unchanged": 0, "kept_changed": [], "no_longer_copied": []}
    new = {}
    for rel in files:
        s, t = src / rel, target / rel
        near = t.parent
        while not near.exists() and near != target:
            near = near.parent
        if not _inside(near, target):
            res["kept_changed"].append(rel + " (its directory leads out of the project repo)")
            continue
        want = _digest(s)
        have = _digest(t) if (t.exists() or t.is_symlink()) else None
        if have == want:
            res["unchanged"] += 1
            new[rel] = want
            continue
        if have is not None and (have == "dir" or owned.get(rel) != have):
            res["kept_changed"].append(rel)
            if rel in owned:
                new[rel] = owned[rel]
            continue
        res["written"].append(rel)
        new[rel] = want
        if dry_run:
            continue
        try:
            if t.is_symlink() or t.exists():
                t.unlink()
            t.parent.mkdir(parents=True, exist_ok=True)
            if s.is_symlink():
                os.symlink(os.readlink(s), t)
            else:
                write_atomic(t, s.read_bytes(), executable=os.access(s, os.X_OK))
        except OSError as exc:
            raise LoomeError(f"cannot copy {rel}: {exc}") from exc
    res["no_longer_copied"] = sorted(set(owned) - set(new))
    if not dry_run and lp:
        write_atomic(lp, dump_json({"generated_by": GENERATED, "source": str(src), "files": new}))
    return res


def delivery_config(src: Path) -> dict | None:
    """.loome/config/project.json from the workspace's project/delivery/ (README "Worked example")."""
    pj = src / "project/delivery/project.json"
    if not pj.is_file():
        return None
    try:
        old = json.loads(pj.read_text())
    except ValueError as exc:
        raise LoomeError(f"{pj} is not valid JSON: {exc}") from exc
    if not isinstance(old, dict):
        raise LoomeError(f"{pj} is not a JSON object")
    delivery = {k: v for k, v in old.items() if k not in ("schema_version", "project_id")}
    if old.get("project_id"):
        delivery["project"] = old["project_id"]
    paths = {}
    if (src / "project/delivery/intake-rules.json").is_file():
        paths["intake_rules"] = "project/delivery/intake-rules.json"
    if (src / "project/delivery/intake.md").is_file():
        paths["intake_guide"] = "project/delivery/intake.md"
    provider = ((old.get("entrypoints") or {}).get("requirements") or {}).get("provider")
    if provider and (src / f"project/delivery/{provider}.md").is_file():
        paths["requirements_provider_rules"] = f"project/delivery/{provider}.md"
    if (src / REGISTRY).is_file():
        paths["repositories"] = REGISTRY
    return {"generated_by": GENERATED, "paths": paths, "delivery": delivery}


def registry_repos(target: Path) -> list[tuple[str, str]]:
    """(url, sibling path) per row of the project's repository registry (loome_install/repos.py)."""
    return repos.registry(target)


def person_skills(src: Path, paths) -> list[str]:
    """--person-skill paths: skill directories of the workspace that go to the env repo."""
    out = []
    for p in paths:
        rel = clean_rel(p, "--person-skill")
        if not (src / rel / "SKILL.md").is_file() or (src / rel).is_symlink():
            raise LoomeError(f"--person-skill {p}: not a skill directory (with SKILL.md) in the workspace")
        out.append(rel)
    return out


def copy_person_skills(src: Path, env_repo: Path, rels: list[str], out) -> list[str]:
    """Copy each skill directory to <env repo>/skills/<name>/ (the person layer); a skill already
    there with other content stays as it is. Returns the paths written, relative to the env repo."""
    wrote = []
    for rel in rels:
        name = os.path.basename(rel)
        for f in _ls(src, "--cached", "--", rel):
            sub = os.path.relpath(f, rel)
            dest = env_repo / "skills" / name / sub
            if (src / f).is_symlink():  # a link could carry a file from outside into the env repo
                print(f"  NOTE    {f}: a symlink, not copied to the env repo", file=out)
                continue
            near = dest.parent
            while not near.exists() and near != env_repo:
                near = near.parent
            if not _inside(near, env_repo):
                print(f"  KEPT    {dest}: its directory leads out of the env repo; not written", file=out)
                continue
            data = (src / f).read_bytes()
            if dest.is_file() and dest.read_bytes() == data:
                continue
            if dest.exists():
                print(f"  KEPT    {dest}: differs in the env repo, not overwritten", file=out)
                continue
            write_atomic(dest, data, executable=os.access(src / f, os.X_OK))
            wrote.append(f"skills/{name}/{sub}")
        print(f"  person skill {name}: in {env_repo / 'skills' / name}", file=out)
    return wrote


def _run(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)


def _tail(text: str, n: int) -> list[str]:
    return [line for line in text.strip().splitlines() if line.strip()][-n:]


def _migrate_summary(text: str) -> list[str]:
    """The parts of migrate's report that matter here: files, warnings, secret names. The rest
    (covered, person, machine, dropped, notes) stays available from `migrate … --dry-run`."""
    out, section, files, names = [], "", [], []
    for line in text.splitlines():
        if line and not line.startswith(" "):
            section = line
            if line.startswith("WARNING"):
                out.append(line)
            continue
        item = " ".join(line.split())
        if not item:
            continue
        if section.startswith("Files"):
            files.append(item)
        elif section.startswith("WARNING"):
            out.append(item)
        elif section.startswith("Secrets"):
            names.append(item.split()[0])
    summary = ", ".join(files) if len(files) <= 6 else f"{len(files)} files"
    out.insert(0, f"files: {summary or 'none'}")
    if names:
        out.append(f"secrets the connectors need (names only): {', '.join(names)}")
    return out


def _git_lit(target: Path, *args: str, input_: str | None = None) -> subprocess.CompletedProcess:
    # Literal pathspecs: a file named `[ab].md` must not also stage `a.md`.
    return subprocess.run(["git", "--literal-pathspecs", "-C", str(target), *args], input=input_,
                          text=True, capture_output=True)


def _commit(target: Path, paths: list[str], message: str, out, force: bool = False) -> bool:
    """Stage exactly these paths (those that exist or are tracked) and commit them; False when
    git refuses. `force` stages files the project's own ignore rules match (copies of files the
    workspace tracked anyway)."""
    paths = [p for p in dict.fromkeys(paths)
             if (target / p).exists() or (target / p).is_symlink()
             or _git_lit(target, "ls-files", "--", p).stdout.strip()]
    if not paths:
        return True
    spec = "\0".join(paths)
    a = _git_lit(target, "add", "-A", *(["-f"] if force else []), "--pathspec-from-file=-",
                 "--pathspec-file-nul", input_=spec)
    if a.returncode != 0:
        print(f"  git add failed: {a.stderr.strip()[-300:]}", file=out)
        return False
    staged = _git_lit(target, "diff", "--cached", "--name-only", "-z", "--", *paths).stdout
    if not staged.strip("\0"):
        return True
    # Commit only these paths (--only), never other work the user already staged there.
    c = _git_lit(target, "commit", "-q", "-m", message, "--only", "--pathspec-from-file=-",
                 "--pathspec-file-nul", input_=spec)
    if c.returncode != 0:
        print(f"  commit failed: {c.stderr.strip()[-300:]}", file=out)
        print("  set git user.name and user.email, then run init again", file=out)
        return False
    print(f"  committed {git(target, 'rev-parse', '--short', 'HEAD').stdout.strip()}: {message}", file=out)
    return True


def _enclosing_repo(path: Path) -> Path | None:
    p = path
    while not p.exists():
        p = p.parent
    r = git(p, "rev-parse", "--show-toplevel", check=False)
    return Path(r.stdout.strip()).resolve() if r.returncode == 0 else None


def _is_repo_root(path: Path) -> bool:
    return path.is_dir() and _enclosing_repo(path) == path.resolve()


def add_secret_names(names: list[str]) -> tuple[Path, list[str], str | None]:
    """Add missing secret names, commented out, to ~/.loome/secrets.env (0600). Values never."""
    f = home() / ".loome" / "secrets.env"
    if f.is_symlink():
        return f, [], f"{f} is a symlink; add the names to the file it points to yourself"
    if f.exists() and f.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        return f, [], f"{f} is readable by others; run: chmod 600 {f}"
    text = f.read_text(encoding="utf-8") if f.exists() else ""
    have = {line.lstrip("# ").split("=", 1)[0].replace("export ", "").strip()
            for line in text.splitlines() if "=" in line}
    add = [n for n in names if n not in have]
    if add:
        body = text + ("" if not text or text.endswith("\n") else "\n")
        body += "".join(f"# {n}=   (fill in the value and remove '# ')\n" for n in add)
        write_atomic(f, body.encode("utf-8"), mode=0o600)
    return f, add, None


def validate(target: Path, src: Path | None, clone: str | None, person: Path | None):
    """Every input check before anything is written (exit 2, nothing changed)."""
    target = target.expanduser().resolve()
    if src is not None and clone:
        raise LoomeError("give either --from (an old workspace) or --clone (the project repo's URL)")
    if target.exists() and not target.is_dir():
        raise LoomeError(f"--to {target} is not a directory")
    outer = _enclosing_repo(target)
    if outer is not None and outer != target:
        raise LoomeError(f"--to {target} is inside the repo {outer}; give a directory outside it")
    if outer is None and target.is_dir() and any(target.iterdir()):
        raise LoomeError(f"--to {target} exists, is not empty and is not a git repo")
    if outer is not None and clone:
        raise LoomeError(f"--clone: {target} is already a repo; drop --clone")
    if src is not None:
        src = src.expanduser().resolve()
        top = git(src, "rev-parse", "--show-toplevel", check=False) if src.is_dir() else None
        if top is None or top.returncode != 0:
            raise LoomeError(f"--from {src} is not a git repo")
        src = Path(top.stdout.strip()).resolve()
        if target == src or src in target.parents or target in src.parents:
            raise LoomeError("--to and --from must be separate directories")
    if person is not None:
        person = person.expanduser().resolve()
        if person.exists() and not _is_repo_root(person):
            raise LoomeError(f"--person {person} exists but is not the root of a git repo")
        if person == target or target in person.parents or person in target.parents:
            raise LoomeError("--person and --to must be separate directories")
    return target, src, person


class Summary:
    def __init__(self):
        self.lines: list[tuple[str, str]] = []

    def add(self, kind: str, text: str) -> None:
        self.lines.append((kind, text))

    def needs_user(self) -> bool:
        return any(k == "NEEDS YOU" for k, _ in self.lines)


def run(source: Path, target: Path, src: Path | None, project: str | None, drop, keep,
        dry_run: bool, out, person: Path | None = None, clone: str | None = None,
        clone_repos: bool = False, person_skill=()) -> int:
    py = sys.executable
    launcher = str(source / "install" / "loome.py")
    target, src, person = validate(target, src, clone, person)
    pskills: list[str] = []
    if src is not None:  # bad --drop/--keep/--person-skill exit 2 before anything is written
        pskills = person_skills(src, person_skill)
        plan = plan_copy(src, loome_skill_names(source), drop, keep, person=pskills)
    elif person_skill:
        raise LoomeError("--person-skill needs --from (the workspace the skill comes from)")
    summary = Summary()
    # The env repo is settled before anything is written (read-only, also in a dry run).
    recorded = None if person is not None else extensions.environment(user_scope().root).get("person_dir")
    env_repo = person or (Path(recorded) if recorded else home() / "code" / ENV_REPO_NAME)
    env_res = env_repo.expanduser().resolve()
    for other, flag in ((target, "--to"), (src, "--from")):
        if other is not None and (env_res == other or other in env_res.parents or env_res in other.parents):
            raise LoomeError(f"the env repo {env_res} and {flag} {other} overlap; pass --person <another dir>")
    env_lost = bool(recorded) and not _is_repo_root(env_repo)
    if not env_lost and not _is_repo_root(env_repo) and env_repo.exists() and any(env_repo.iterdir()):
        raise LoomeError(f"{env_repo} exists, is not empty and is not a git repo; pass --person")

    def step(name: str) -> None:
        print(f"== {name}", file=out)

    # 1. user install
    step("install --user")
    p = _run([py, launcher, "install", "--user"] + (["--dry-run"] if dry_run else []), source)
    for line in _tail(p.stdout + p.stderr, 2):
        print(f"  {line}", file=out)
    if p.returncode != 0:
        print(f"loome init: install exited {p.returncode}; nothing else was done", file=out)
        return EXIT_BLOCKED

    # 2. person layer
    step("person layer (env repo)")
    # A repo init created whose first commit never happened (migrate user or the commit failed)
    # is unfinished: the step runs again.
    unfinished = (_is_repo_root(env_repo) and person is None
                  and git(env_repo, "rev-parse", "-q", "--verify", "HEAD", check=False).returncode != 0)
    if env_lost:
        print(f"  {env_repo}: recorded by the last restore, but no longer a git repo; not recreated", file=out)
        summary.add("NEEDS YOU", f"the env repo {env_repo} is gone: check it out again there, or pass "
                                 "--person <env repo checkout>")
        env_repo = None
    elif _is_repo_root(env_repo) and not unfinished:
        print(f"  {env_repo}: {'given' if person else 'recorded by the last restore' if recorded else 'found'}",
              file=out)
        summary.add("PASS", f"person layer from {env_repo}")
    else:
        print(f"  first machine: new local env repo {env_repo}, from this machine's host settings "
              "(migrate user); nothing is pushed", file=out)
        if not dry_run:
            env_repo.mkdir(parents=True, exist_ok=True)
            if not unfinished:
                git(env_repo, "init", "-q", "-b", "main")
            write_atomic(env_repo / "README.md", ENV_README.encode("utf-8"))
            m = _run([py, launcher, "migrate", "user", "--to", str(env_repo)], source)
            for line in _migrate_summary(m.stdout + m.stderr):
                print(f"  {line}", file=out)
            if m.returncode != 0:
                print(f"loome init: migrate user exited {m.returncode}; stopped", file=out)
                return EXIT_BLOCKED
            if not _commit(env_repo, ["README.md", "connectors.json", "environments"],
                           "loome init: person layer from this machine", out):
                return EXIT_BLOCKED
        summary.add("NOTE", f"env repo {env_repo} is local only; to keep it, add a private remote: "
                            f"git -C {env_repo} remote add origin <private git URL>; "
                            f"git -C {env_repo} push -u origin main")
    if pskills:
        if env_repo is None:
            summary.add("NEEDS YOU", f"person skills {', '.join(pskills)} not copied: no env repo")
        elif dry_run:
            print(f"  would copy person skills to {env_repo}/skills/: {', '.join(pskills)}", file=out)
        else:
            written = copy_person_skills(src, env_repo, pskills, out)
            if not _commit(env_repo, written, "loome init: person skills from the workspace", out):
                return EXIT_BLOCKED

    # 3. project repo
    step(f"project repo {target}")
    is_repo = _is_repo_root(target)
    if is_repo:
        print("  exists", file=out)
    elif clone:
        print(f"  git clone {clone}", file=out)
        if not dry_run:
            c = subprocess.run(["git", "clone", "-q", clone, str(target)], capture_output=True, text=True)
            if c.returncode != 0:
                print(f"loome init: clone failed: {c.stderr.strip()[-300:]}", file=out)
                return EXIT_BLOCKED
            is_repo = True
    else:
        print("  git init (branch main)", file=out)
        if not dry_run:
            target.mkdir(parents=True, exist_ok=True)
            git(target, "init", "-q", "-b", "main")
            is_repo = True
    if is_repo and git(target, "diff", "--cached", "--name-only").stdout.strip():
        print("loome init: the project repo's index has staged changes; commit or unstage them "
              "first (init commits only its own files, before restore)", file=out)
        return EXIT_BLOCKED

    # 4-5. copy, migrate config, project config
    wrote: list[str] = []
    slug = project
    if src is not None:
        step(f"copy from {src}")
        rep = plan["report"]
        res = copy_files(src, target, plan["copy"], dry_run)
        wrote += res["written"]
        print(f"  {len(plan['copy'])} files: {len(res['written'])} written, {res['unchanged']} unchanged "
              "(working-tree content: uncommitted edits in the workspace are included)", file=out)
        links = [p for p, why in rep["left_out"].items() if why.startswith("link does not resolve")]
        for prefix, why in rep["left_out"].items():
            under = any(prefix.startswith(o + "/") for o in rep["left_out"])
            if prefix not in links and not under:
                print(f"  left out {prefix}  ({why})", file=out)
        if links:
            print(f"  left out {len(links)} links that no longer resolve: "
                  f"{', '.join(os.path.basename(p) for p in links)}", file=out)
        if rep["untracked_left_out"]:
            u = rep["untracked_left_out"]
            print(f"  left out {len(u)} untracked file(s) (copy one with --keep PATH): "
                  f"{', '.join(u[:5])}{' …' if len(u) > 5 else ''}", file=out)
        for c in rep["partial_containers"]:
            q = shlex.quote
            only = " ".join(f"--keep {q(c['path'] + '/skills/' + s)}" for s in c["kept"])
            print(f"  REVIEW  {c['path']}: loome replaces its skills {', '.join(c['replaced'])}, and "
                  f"may replace its other files (docs, tools) too; copied all but those skills. To keep "
                  f"only its other skills: --drop {q(c['path'])} {only}; to keep the rest as well: "
                  f"--keep {q(c['path'])}", file=out)
        for r in rep["review"]:
            print(f"  REVIEW  {r}: holds no skills, next to modules loome replaces; --drop {r} "
                  "if loome replaces it too, --keep it otherwise", file=out)
        n_review = len(rep["partial_containers"]) + len(rep["review"])
        if n_review:
            summary.add("NEEDS YOU", f"{n_review} REVIEW item(s) in the copy step: settle each with "
                                     "--drop/--keep by a recorded decision, or ask the user")
        print(f"  project skills: {', '.join(rep['kept_skills']) or 'none'}", file=out)
        if rep["unlinked_skills"]:
            print(f"  NOTE    not linked in .agents/skills (hosts will not list them): "
                  f"{', '.join(rep['unlinked_skills'])}", file=out)
        for rel in res["kept_changed"]:
            print(f"  KEPT    {rel}: changed in the project repo, not overwritten", file=out)
        for rel in res["no_longer_copied"]:
            print(f"  NOTE    {rel}: copied before, no longer copied; remove it by hand if unwanted", file=out)

        step("migrate config")
        if not is_repo:  # dry run on a new repo: migrate needs the repo to exist
            print("  would run: migrate config --from <workspace> --to <project repo>", file=out)
        else:
            p = _run([py, launcher, "migrate", "config", "--from", str(src), "--to", str(target)]
                     + (["--dry-run"] if dry_run else []), source)
            for line in _migrate_summary(p.stdout + p.stderr):
                print(f"  {line}", file=out)
            if p.returncode != 0:
                print(f"loome init: migrate config exited {p.returncode}; stopped", file=out)
                for line in _tail(p.stdout + p.stderr, 5):
                    print(f"  {line}", file=out)
                return EXIT_BLOCKED

        step("project config")
        cfg = delivery_config(src)
        dest = target / ".loome/config/project.json"
        if cfg is None:
            print("  no project/delivery/project.json in the source; none written", file=out)
        else:
            if project:
                cfg["delivery"]["project"] = project
            current = None
            if dest.is_file():
                try:
                    current = json.loads(dest.read_text())
                except ValueError:
                    current = {}
            if current is not None and current.get("generated_by") != GENERATED:
                print(f"  KEPT    {dest.relative_to(target)}: written by hand, not replaced", file=out)
                slug = slug or ((current.get("delivery") or {}).get("project"))
            else:
                slug = slug or cfg["delivery"].get("project")
                if current == cfg:
                    print("  unchanged", file=out)
                else:
                    print("  wrote .loome/config/project.json (delivery settings, paths)", file=out)
                    if not dry_run:
                        write_atomic(dest, dump_json(cfg))
                    wrote.append(".loome/config/project.json")
    slug = slug or target.name

    if dry_run:
        print(f"loome init: dry run; would commit, import records as project {slug!r}, check the "
              "business repos, restore and run doctor", file=out)
        return EXIT_OK

    # 6. commit before restore
    step("commit")
    if not (_commit(target, wrote, "loome init: project layer" + (f" from {src.name}" if src else ""),
                    out, force=True)
            and _commit(target, [".loome/config"], "loome init: project config", out)):
        return EXIT_BLOCKED

    # 7. records
    if src is not None and any((src / d).is_dir() for d in
                               ("project/iterations", "local/intake/items", "local/requirements")):
        step(f"project records (project {slug})")
        data = str(user_scope().root / "core/store/loome_data.py")
        p = _run([py, "-B", data, "init"], target)
        if p.returncode != 0:
            print(f"  data init failed: {_tail(p.stdout + p.stderr, 1)}", file=out)
            return EXIT_BLOCKED
        p = _run([py, "-B", data, "import", "--from", "iteration-record", "--root", str(src),
                  "--project", slug], target)
        try:
            env = json.loads(p.stdout)
        except ValueError:
            env = {"ok": False, "error": {"message": _tail(p.stdout + p.stderr, 1)}}
        if not env.get("ok"):
            print(f"  import failed: {env.get('error')}", file=out)
            return EXIT_BLOCKED
        d = env["data"]
        print(f"  {d.get('created', 0)} created, {d.get('updated', 0)} updated, "
              f"{d.get('unchanged', 0)} unchanged; {len(d.get('issues', []))} issue(s) to check by hand "
              "(the import's --dry-run lists them)", file=out)
        summary.add("PASS", f"records imported as project {slug}")

    # 8. business repos
    registered = registry_repos(target)
    if registered:
        step("business repos (repository registry)")
        missing = []
        for url, rel in registered:
            dest = (target / rel).resolve()
            if _is_repo_root(dest):
                continue
            if dest.exists() and any(dest.iterdir()):
                print(f"  NOTE    {dest} exists but is not a git repo; left alone", file=out)
                continue
            if clone_repos:
                c = subprocess.run(["git", "clone", "-q", url, str(dest)], capture_output=True, text=True)
                if c.returncode == 0:
                    print(f"  cloned {dest.name}", file=out)
                    continue
                print(f"  clone of {dest.name} failed: {c.stderr.strip()[-200:]}", file=out)
            missing.append((url, dest))
        present = len(registered) - len(missing)
        print(f"  {present} of {len(registered)} present", file=out)
        for url, dest in missing:
            print(f"  missing {dest.name}: git clone {url} {dest}", file=out)
        if missing:
            summary.add("NEEDS YOU", f"{len(missing)} business repo(s) not cloned: run the clone "
                                     "commands above, or rerun init with --clone-repos")
        else:
            summary.add("PASS", f"business repos: {present} present")

    # 9. restore and secrets
    step("restore --env local")
    cmd = [py, launcher, "restore", "--env", "local", "--repo", str(target)]
    if env_repo is not None and _is_repo_root(env_repo):
        cmd += ["--person", str(env_repo)]
    p = _run(cmd, source)
    text = p.stdout + p.stderr
    for line in text.splitlines():
        if line.startswith(("clone ", "CONFLICT", "BLOCKED", "loome")) or "refus" in line:
            print(f"  {line}", file=out)
    if p.returncode not in (0, 3):
        print(f"loome init: restore exited {p.returncode}", file=out)
        for line in _tail(text, 4):
            print(f"  {line}", file=out)
        return EXIT_BLOCKED
    if not _commit(target, [".gitignore"], "loome init: retention ignore block", out):
        return EXIT_BLOCKED
    missing = re.findall(r"^MISSING secret (\S+)", text, re.M)
    if missing:
        f, added, err = add_secret_names(missing)
        if err:
            summary.add("NEEDS YOU", err)
        print(f"  secrets missing: {', '.join(missing)}" +
              (f"; added their names (commented out) to {f}" if added else ""), file=out)
        summary.add("NEEDS YOU", f"secret values for {', '.join(missing)}: fill them in {f} "
                                 "(only the user has them), then rerun init or restore")
    else:
        summary.add("PASS", "restore (connectors, permissions, retention)")

    # Sessions in the registered business repos get this project's rules and config.
    if registered and (target / ".loome" / "config").is_dir():
        step("repos sync (project rules in business repo sessions)")
        p = _run([py, launcher, "repos", "sync", "--project", str(target)], source)
        for line in _tail(p.stdout + p.stderr, 4):
            print(f"  {line}", file=out)
        if p.returncode == 0:
            summary.add("PASS", "repos sync: sessions in the cloned business repos get the project rules")
        elif p.returncode == 1:
            summary.add("NEEDS YOU", "repos sync reported conflicts (above): a repo belongs to "
                                     "another project; decide which one it belongs to")
        else:
            summary.add("NEEDS YOU", f"repos sync could not run (exit {p.returncode}, above)")

    # 10. doctor
    step("doctor --user")
    p = _run([py, str(user_scope().root / "install/loome.py"), "doctor", "--user"], target)
    for line in _tail(p.stdout + p.stderr, 3):
        print(f"  {line}", file=out)
    summary.add("PASS" if p.returncode == 0 else "NEEDS YOU",
                "doctor --user" + ("" if p.returncode == 0 else ": see the problems above"))
    if p.returncode != 0:
        summary.add("NOTE", "repair: rerun init, or follow the loome-doctor skill")

    step("summary")
    for kind, line in summary.lines:
        print(f"  {kind:9} {line}", file=out)
    done = not summary.needs_user()
    print(f"loome init: {'done' if done else 'done; the NEEDS YOU lines are for the user'}", file=out)
    return EXIT_OK if done else EXIT_NEEDS_USER
