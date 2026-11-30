"""loome sync: keep this machine's config and records in the config repos, and the repos in step.

    loome.py sync [--repo PROJECT] [--no-push] [--strategy mine|theirs|merge] [--replace] [--yes]
    loome.py sync --hook pre-commit|pre-push --repo PROJECT     (what the git hooks run)

The config repos are the user's env repo (the person layer the last restore landed) and each
project repo restore set up on this machine (a clone with a committed `.loome/config/`; business
repos and repo installs are not config repos). Design: docs/decisions.md "2026-11-30 (config
sync: decided by the agent)". In order:

 1. Pull (`git pull --rebase`) each config repo that has an upstream, so another machine's
    changes come first. Not in the pre-commit hook (no network while committing).
 2. Capture (the `local` environment only): this machine's host settings go into the env repo
    through `migrate user`'s merge (confmerge, three-way against what this machine wrote last).
    A conflict is settled by --strategy, at a terminal by the user, and in a hook by keeping the
    repo's value (reported, never overwritten).
 3. Records: each repo's export is merged into the local store, then the store's part is
    exported back, sorted and stable (`loome data export --stable`): the user part
    (`records.loome.jsonl` at the env repo root) and each project's part
    (`.loome/records.loome.jsonl`). The git merge driver is registered for both files, so a
    pull merges records, not lines. A bot run writes no user part (the owner's env repo).
 4. Commit: the env repo gets a `loome sync` commit of loome's files only. A project repo's
    records file joins the commit being made (pre-commit hook), or gets its own commit.
 5. Push (not in the pre-commit hook, not with --no-push or `"sync": {"push": false}`): each
    repo that has an upstream is pushed there, never forced; no remote is ever added.

`"sync": {"auto": false}` in the user install's config/loome.json turns the hooks off. Restore
writes the hooks (`pre-commit`, `pre-push`) into each project repo's own git hooks directory,
clone-local; a repo whose hooks belong to a hook manager gets a NOTE with the line to add.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

from . import extensions, migrate, retention
from .common import CONFIG_NAME, LEDGER_NAME, LOCAL_NAME, LOOME_DIRNAME, LoomeError, Scope, \
    resolve_state_root

USER_RECORDS = "records.loome.jsonl"  # at the env repo root
PROJECT_RECORDS = f"{LOOME_DIRNAME}/records.loome.jsonl"  # in a project repo
PERSON_FILES = ("connectors.json", "environments", USER_RECORDS)  # what sync commits in the env repo
HOOK_MARK = "# loome sync hook"
ACTIVE = "LOOME_SYNC_ACTIVE"  # set while loome itself commits: the hooks then do nothing
HOOKS = ("pre-commit", "pre-push")
EXIT_OK, EXIT_PROBLEM, EXIT_INPUT, EXIT_NEEDS_USER = 0, 1, 2, 3


def settings(root: Path) -> dict:
    """`sync` in the user install's config/loome.json: auto (the hooks) and push, both on."""
    try:
        data = json.loads((root / CONFIG_NAME / "loome.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    cfg = data.get("sync") if isinstance(data, dict) and isinstance(data.get("sync"), dict) else {}
    return {"auto": cfg.get("auto", True) is not False, "push": cfg.get("push", True) is not False}


def _clean_env() -> dict:
    """The environment for git in another repo: a hook's GIT_DIR / GIT_INDEX_FILE are not its."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def git(repo: Path, *args: str, own: bool = False) -> subprocess.CompletedProcess:
    env = dict(os.environ if own else _clean_env(), **{ACTIVE: "1"})
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env,
                          stdin=subprocess.DEVNULL)


def project_slug(repo: Path) -> str:
    """The project's records slug: delivery.project of its project.json, else the repo's name
    (the same default init imports with)."""
    try:
        data = json.loads((repo / LOOME_DIRNAME / CONFIG_NAME / "project.json").read_text(encoding="utf-8"))
        slug = (data.get("delivery") or {}).get("project")
    except (OSError, ValueError, AttributeError):
        slug = None
    return slug or repo.name


def is_project_repo(repo: Path) -> bool:
    """A config repo of the project kind: a committed .loome/config/, no repo install of its own."""
    return ((repo / ".git").exists() and not (repo / LOOME_DIRNAME / LEDGER_NAME).is_file()
            and retention.controlled(repo))


def project_repos(user: Scope) -> list[Path]:
    try:
        clones = json.loads((user.local / "restored-clones.json").read_text(encoding="utf-8"))["clones"]
    except (OSError, ValueError, KeyError, TypeError):
        clones = []
    return [Path(c) for c in clones if is_project_repo(Path(c))]


def env_repo(user: Scope) -> Path | None:
    person = extensions.environment(user.root).get("person_dir")
    return Path(person) if person and (Path(person) / ".git").exists() else None


def upstream(repo: Path) -> str | None:
    p = git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    return p.stdout.strip() if p.returncode == 0 and p.stdout.strip() else None


def _store(user: Scope, *args: str) -> tuple[int, dict]:
    db = resolve_state_root(user)[0] / "data" / "loome.db"
    script = user.root / "core" / "store" / "loome_data.py"
    p = subprocess.run([sys.executable, "-B", str(script), "--db", str(db), *args],
                       capture_output=True, text=True, env=_clean_env(), stdin=subprocess.DEVNULL)
    try:
        data = json.loads(p.stdout)
    except ValueError:
        data = {"ok": False, "error": {"message": (p.stdout + p.stderr).strip()[-300:]}}
    return p.returncode, data


def store_exists(user: Scope) -> bool:
    return (resolve_state_root(user)[0] / "data" / "loome.db").is_file()


def records(user: Scope, repo: Path, part: str, slug: str | None = None,
            export: bool = True) -> tuple[bool, list[str]]:
    """Merge the repo's records file into the store, then (export=True) write the store's part
    back. Returns (file changed, notes)."""
    rel = USER_RECORDS if part == "user" else PROJECT_RECORDS
    path = repo / rel
    notes = []
    if not store_exists(user):
        if not path.is_file():
            return False, notes  # no records anywhere yet
        code, res = _store(user, "init")
        if code != 0:
            return False, [f"cannot create the data store: {res.get('error')}"]
    if path.is_file():
        code, res = _store(user, "merge", str(path), *(["--include-private"] if part == "user" else []))
        if code != 0 or not res.get("ok"):
            return False, [f"{path}: not merged ({(res.get('error') or {}).get('message')})"]
        d = res["data"]
        if d.get("added") or d.get("fast_forwarded"):
            notes.append(f"{len(d.get('added', []))} record(s) added and "
                         f"{len(d.get('fast_forwarded', []))} updated from {path}")
        if d.get("conflicts"):
            notes.append(f"{len(d['conflicts'])} record(s) changed on both sides: settle them with "
                         "`loome data conflicts` and `loome data resolve`")
    # The merge driver for this file, clone-local (store_merge.setup; tracked files untouched).
    _store(user, "setup-merge", "--repo", str(repo), "--pattern", rel)
    if not export:
        return False, notes
    flag = ["--user"] if part == "user" else ["--project", slug or project_slug(repo)]
    code, res = _store(user, "export", *flag, "--stable", "--out", str(path))
    if code != 0 or not res.get("ok"):
        return False, notes + [f"{path}: not exported ({(res.get('error') or {}).get('message')})"]
    return bool(res["data"].get("changed")), notes


def unsynced(user: Scope) -> list[str]:
    """doctor: records the store has that a config repo's file does not hold (yet)."""
    if not store_exists(user):
        return []
    out = []
    targets = [(r, "user") for r in [env_repo(user)] if r] + [(r, "project") for r in project_repos(user)]
    for repo, part in targets:
        rel = USER_RECORDS if part == "user" else PROJECT_RECORDS
        flag = ["--user"] if part == "user" else ["--project", project_slug(repo)]
        p = subprocess.run([sys.executable, "-B", str(user.root / "core/store/loome_data.py"), "--db",
                            str(resolve_state_root(user)[0] / "data" / "loome.db"), "export", *flag,
                            "--stable"], capture_output=True, text=True, env=_clean_env(),
                           stdin=subprocess.DEVNULL)
        if p.returncode != 0:
            continue
        want = p.stdout.rstrip("\n") + "\n"
        have = (repo / rel).read_text(encoding="utf-8") if (repo / rel).is_file() else None
        lines = want.count("\n") - 2  # minus the meta and end lines
        if have != want and lines > 0:
            out.append(f"records not yet synced into {repo / rel} (the store's {part} part: "
                       f"{lines} line(s)); run `python3 {user.ref}/install/loome.py sync`")
    return out


def capture(source: Path, env_dir: Path, merge, out) -> tuple[int, list[str]]:
    """This machine's host settings into the env repo (migrate user's merge). (code, diff lines)."""
    buf = io.StringIO()
    code = migrate.run_user(source, env_dir, False, True, buf, merge)
    try:
        rep = json.loads(buf.getvalue())
    except ValueError:
        return code, [line for line in buf.getvalue().splitlines() if line.strip()][-3:]
    lines = [f"{f}: {line}" for f, ls in sorted((rep.get("diff") or {}).items()) for line in ls]
    lines += [f"CONFLICT {c}" for c in rep.get("conflicts", [])]
    return code, lines


def drift(source: Path, user: Scope) -> list[str]:
    """doctor: the host settings and the env repo differ (what sync would write)."""
    env = extensions.environment(user.root)
    repo = env_repo(user)
    if repo is None or env.get("env") != "local":
        return []
    from . import confmerge  # noqa: PLC0415
    try:
        _m, files = migrate.build_user(source)
    except Exception:  # noqa: BLE001 - a broken host file is migrate's to report
        return []
    base = migrate.base_dir(repo)
    diff = []
    for name in migrate.USER_FILES:
        theirs = migrate._load_json(repo / name)
        mine = json.loads(files[name]) if name in files else {}
        b = migrate._load_json(base / name) if base else None
        if theirs is None and not mine:
            continue
        plan = confmerge.Plan(theirs or {}, mine, b)
        diff += [f"{name}: {line}" for line in plan.describe()]
    if not diff:
        return []
    shown = "; ".join(diff[:4]) + (f"; … {len(diff) - 4} more" if len(diff) > 4 else "")
    return [f"the host settings and the env repo {repo} differ ({shown}); run "
            f"`python3 {user.ref}/install/loome.py sync` to capture them"]


def commit(repo: Path, paths: list[str], message: str, own: bool = False) -> tuple[bool, str]:
    """Commit exactly these paths (when they changed). (committed, error)."""
    paths = [p for p in paths if (repo / p).exists() or git(repo, "ls-files", "--", p, own=own).stdout.strip()]
    if not paths:
        return False, ""
    a = git(repo, "add", "-A", "--", *paths, own=own)
    if a.returncode != 0:
        return False, a.stderr.strip()[-200:]
    if not git(repo, "diff", "--cached", "--name-only", "--", *paths, own=own).stdout.strip():
        return False, ""
    c = git(repo, "commit", "-q", "-m", message, "--only", "--", *paths, own=own)
    return (c.returncode == 0), ("" if c.returncode == 0 else c.stderr.strip()[-200:])


def pull(repo: Path) -> str | None:
    """Rebase onto the upstream when there is one; None when fine, else why not."""
    if not upstream(repo):
        return None
    if git(repo, "status", "--porcelain", "--untracked-files=no").stdout.strip():
        return "has uncommitted changes; not pulled"
    p = git(repo, "pull", "-q", "--rebase")
    if p.returncode != 0:
        git(repo, "rebase", "--abort")
        return f"pull failed ({p.stderr.strip()[-160:]}); left as it was"
    return None


def push(repo: Path) -> tuple[bool, str]:
    """Push to the upstream the user set (never forced). (pushed, note)."""
    up = upstream(repo)
    if not up:
        return False, "no upstream: nothing pushed (set one with `git push -u <remote> <branch>`)"
    ahead = git(repo, "rev-list", "--count", "@{u}..HEAD").stdout.strip()
    if ahead in ("", "0"):
        return False, f"in step with {up}"
    p = git(repo, "push", "-q")
    if p.returncode != 0:
        why = pull(repo)
        p = git(repo, "push", "-q") if why is None else p
    if p.returncode != 0:
        return False, f"push to {up} failed: {p.stderr.strip()[-160:]}"
    return True, f"pushed {ahead} commit(s) to {up}"


# --- hooks ---------------------------------------------------------------------------------


def hook_text(event: str) -> str:
    return (f"#!/bin/sh\n{HOOK_MARK} (written by loome restore; remove this file to turn it off,\n"
            "# or set \"sync\": {\"auto\": false} in ~/.loome/config/loome.json)\n"
            f"[ -n \"${ACTIVE}\" ] && exit 0\n"
            "f=\"$HOME/.loome/install/loome.py\"; [ -f \"$f\" ] || exit 0\n"
            f"python3 \"$f\" sync --hook {event} --repo \"$(git rev-parse --show-toplevel)\" || true\n"
            "exit 0\n")


def _hooks_dir(repo: Path) -> Path | None:
    if git(repo, "config", "--get", "core.hooksPath").stdout.strip():
        return None
    p = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(p.stdout.strip()) / "hooks" if p.returncode == 0 else None


def install_hooks(repo: Path) -> list[str]:
    """Write loome's sync hooks into the repo's own hooks directory (clone-local). Returns notes."""
    hooks = _hooks_dir(repo)
    line = f"python3 \"$HOME/.loome/install/loome.py\" sync --hook <pre-commit|pre-push> --repo \"$(git rev-parse --show-toplevel)\""
    if hooks is None:
        return [f"{repo}: its git hooks belong to a hook manager (core.hooksPath); to sync with its "
                f"commits and pushes add to its pre-commit and pre-push hooks: {line}"]
    notes = []
    for event in HOOKS:
        path = hooks / event
        want = hook_text(event)
        if path.is_file() and HOOK_MARK not in path.read_text(encoding="utf-8", errors="replace"):
            notes.append(f"{path} is the repo's own hook; to sync with its {event} add: "
                         f"{line.replace('<pre-commit|pre-push>', event)}")
            continue
        if not path.is_file() or path.read_text(encoding="utf-8") != want:
            hooks.mkdir(parents=True, exist_ok=True)
            path.write_text(want, encoding="utf-8")
            path.chmod(0o755)
    return notes


def hook_problems(user: Scope) -> list[str]:
    if not settings(user.root)["auto"]:
        return []
    out = []
    for repo in project_repos(user):
        hooks = _hooks_dir(repo)
        if hooks is None:
            continue  # NOTEd at restore: a hook manager's
        missing = [e for e in HOOKS if not (hooks / e).is_file()]
        if missing:
            out.append(f"{repo}: sync hooks missing ({', '.join(missing)}); its commits and pushes "
                       "do not sync the config repos; run restore for it")
    return out


# --- the command ---------------------------------------------------------------------------


def run(source: Path, user: Scope, repo: Path | None, hook: str | None, no_push: bool,
        merge, out) -> int:
    cfg = settings(user.root)
    if hook and (not cfg["auto"] or os.environ.get(ACTIVE)):
        return EXIT_OK
    env = extensions.environment(user.root)
    env_name = env.get("env")
    person = env_repo(user)
    if repo is not None:
        repo = repo.resolve()
        if not is_project_repo(repo):
            if hook:
                return EXIT_OK
            raise LoomeError(f"--repo {repo}: not a project repo (a clone with a committed "
                             ".loome/config/ and no repo install of its own)")
        projects = [repo]
    else:
        projects = project_repos(user)
    if hook:
        projects = [repo] if repo else []
    pushing = not no_push and cfg["push"] and hook != "pre-commit"
    needs, problems = [], []

    def say(text: str) -> None:
        print(f"  {text}", file=out)

    print(f"loome sync: environment {env_name or 'none'}"
          + (f", hook {hook}" if hook else "") + ("" if pushing else ", no push"), file=out)
    # Records with a user part go to the env repo, except in a bot run (the owner's repo).
    person_records = person is not None and env_name != "bot"

    # 1. pull
    if pushing:
        for r in ([person] if person else []) + ([] if hook else projects):
            why = pull(r)
            if why:
                say(f"NOTE    {r}: {why}")

    # 2. capture
    if person is not None and env_name == "local":
        code, lines = capture(source, person, merge, out)
        for line in lines:
            say(("" if line.startswith("CONFLICT") else "settings ") + line)
        if code == migrate.EXIT_CONFLICT:
            needs.append(f"host settings not captured into {person}: settle the conflicts above "
                         "with --strategy mine|theirs|merge (or run sync at a terminal)")
        elif code != migrate.EXIT_OK:
            problems.append(f"capture into {person} exited {code}")

    # 3. records
    for r, part in ([(person, "user")] if person_records else []) + [(p, "project") for p in projects]:
        changed, notes = records(user, r, part)
        for note in notes:
            say(f"records {note}")
        if changed:
            say(f"records: {r / (USER_RECORDS if part == 'user' else PROJECT_RECORDS)} updated")

    # 4. commit
    if person is not None:
        ok, err = commit(person, list(PERSON_FILES), "loome sync: settings and records from this machine")
        if err:
            problems.append(f"{person}: commit failed: {err}")
        elif ok:
            say(f"committed in {person}")
    for p in projects:
        if hook == "pre-commit":
            a = git(p, "add", "--", PROJECT_RECORDS, own=True) if (p / PROJECT_RECORDS).is_file() else None
            if a is not None and a.returncode != 0:
                problems.append(f"{p}: could not stage {PROJECT_RECORDS}: {a.stderr.strip()[-160:]}")
            continue
        if hook:
            continue
        ok, err = commit(p, [PROJECT_RECORDS], "loome sync: records")
        if err:
            problems.append(f"{p}: commit failed: {err}")
        elif ok:
            say(f"committed {PROJECT_RECORDS} in {p}")

    # 5. push
    if pushing:
        for r in ([person] if person else []) + ([] if hook else projects):
            done, note = push(r)
            say(f"{'pushed ' if done else ''}{r}: {note}")
    for p in problems:
        print(f"PROBLEM {p}", file=out)
    for n in needs:
        print(f"NEEDS YOU {n}", file=out)
    if problems:
        return EXIT_PROBLEM
    return EXIT_NEEDS_USER if needs else EXIT_OK
