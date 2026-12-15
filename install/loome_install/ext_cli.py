"""`loome ext`: manage the user's own extensions in their env repo.

    loome.py ext list [--json]
    loome.py ext check [--repo CLONE]
    loome.py ext add skill NAME --from DIR
    loome.py ext add hook NAME --from FILE --event EVENT [--matcher RE] [--timeout S]
    loome.py ext add rule NAME --from FILE.md
    loome.py ext add connector NAME --server JSON
    loome.py ext add external NAME --git URL --ref COMMIT [--path SUBDIR] [--of skill|rule]
    loome.py ext enable|disable|remove NAME
    common: [--person DIR] [--env ENV] [--no-push]; add also [--hosts a,b] [--description T]
            [--version V] [--requires-command C ...] [--requires-secret NAME ...]

The env repo checkout is --person, or the one the last restore used. Changes
are written there, landed and rendered by a restore of the last environment
(default `local`) without clones, and then committed (only the paths this
action changed) and pushed to the env repo's upstream (skipped with --no-push,
sync.push=false, or no upstream). `remove` moves the extension's files to
<state root>/ext-removed/ instead of deleting them. list and check work from
an installed copy; the rest need a loome source checkout, like restore.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from . import extensions, installer, mcp_config, pointers, restore, sync
from .common import SAFE_GIT_CONFIG, LoomeError, dump_json, resolve_state_root, user_scope

EXIT_OK, EXIT_PROBLEMS = 0, 1


def _person(arg: Path | None, root: Path) -> Path:
    if arg is not None:
        path = arg.expanduser().resolve()
    else:
        known = extensions.environment(root).get("person_dir")
        if not known:
            raise LoomeError("no env repo known yet: pass --person <env repo checkout>")
        path = Path(known)
    if not path.is_dir():
        raise LoomeError(f"--person {path}: not a directory")
    return path


def _manifest(person: Path) -> dict:
    extensions.load_manifest(person)  # validates
    path = person / extensions.MANIFEST
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"extensions": {}}


def _write_manifest(person: Path, data: dict) -> None:
    data["extensions"] = dict(sorted(data["extensions"].items()))
    (person / extensions.MANIFEST).write_bytes(dump_json(data))


def _taken(source: Path) -> set:
    scope = user_scope()
    names = {Path(s).name for s in pointers.skills_in(source)}
    return names | {s.get("id") for s in pointers.load_specs(source, scope) if s.get("kind") == "hook"}


def _connectors(person: Path) -> dict:
    path = person / "connectors.json"
    if not path.is_file():
        return {"servers": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    data.setdefault("servers", {})
    return data


def _ext_paths(kind: str | None, name: str) -> list[str]:
    """Relative paths in the env repo owned by a single extension action."""
    paths = [extensions.MANIFEST]
    if kind == "skill":
        paths.append(f"skills/{name}")
    elif kind == "hook":
        paths.append(f"hooks/{name}")
    elif kind == "rule":
        paths.append(f"rules/{name}.md")
    elif kind == "connector":
        paths.append("connectors.json")
    return paths


def _skill_files(src: Path) -> set[str]:
    """Select files before copying them out of the source repository's ignore context."""
    files = set()
    for directory, dirs, names in os.walk(src):
        folder = Path(directory)
        if folder != src and ".git" in dirs + names:
            raise LoomeError(f"--from {src}: nested repository; import its skill separately")
        dirs[:] = [d for d in dirs if d != ".git"]
        if any((folder / n).is_symlink() for n in dirs + names):
            raise LoomeError(f"--from {src}: holds symlinks; copy their targets in instead")
        files.update(str((folder / n).relative_to(src)) for n in names if n != ".git")
    if any((p / ".git").exists() for p in (src, *src.parents)):
        proc = subprocess.run(["git", "-C", str(src), *SAFE_GIT_CONFIG, "check-ignore", "--no-index",
                               "-z", "--stdin"], input=b"".join(os.fsencode(f) + b"\0" for f in files),
                              capture_output=True, env=sync._clean_env())
        if proc.returncode not in (0, 1):
            raise LoomeError(f"--from {src}: cannot check source git ignores")
        files.difference_update(os.fsdecode(proc.stdout).split("\0"))
    if "SKILL.md" not in files:
        raise LoomeError(f"--from {src}: missing or ignored SKILL.md")
    return files


def add(source: Path, person: Path, kind: str, name: str, args) -> str:
    if not extensions.NAME_RE.match(name):
        raise LoomeError(f"{name!r}: names are lower-case letters, digits, '.', '_' or '-'")
    if name in _taken(source):
        raise LoomeError(f"{name!r}: a loome skill or hook already has this name")
    if name in extensions.collect(person):
        raise LoomeError(f"{name!r}: the env repo already has an extension with this name")
    entry = {"kind": kind}
    for key in ("description", "version"):
        if getattr(args, key):
            entry[key] = getattr(args, key)
    if args.hosts:
        entry["hosts"] = [h for h in args.hosts.split(",") if h]
    req = {k: v for k, v in (("commands", args.requires_command),
                             ("secrets", args.requires_secret)) if v}
    if req:
        entry["requires"] = req
    src = Path(args.from_).expanduser().resolve() if args.from_ else None
    if kind in ("skill", "hook", "rule") and src is None:
        raise LoomeError(f"ext add {kind} needs --from")
    if kind == "hook":
        if not args.event:
            raise LoomeError("ext add hook needs --event")
        entry.update(event=args.event, run=src.name)
        if args.matcher:
            entry["matcher"] = args.matcher
        if args.timeout is not None:
            entry["timeout"] = args.timeout
    if kind == "external":
        if not (args.git and args.ref):
            raise LoomeError("ext add external needs --git and --ref")
        entry["source"] = {"git": args.git, "ref": args.ref}
        if args.path:
            entry["source"]["path"] = args.path
        entry["of"] = args.of or "skill"
    if kind == "connector" and not args.server:
        raise LoomeError("ext add connector needs --server '<JSON server definition>'")
    extensions.validate(name, entry)

    # Copy content (checked first, then written).
    if kind == "skill":
        if Path(args.from_).expanduser().is_symlink():
            raise LoomeError(f"--from {src}: expected a directory, not a symlink")
        files = _skill_files(src)
        if pointers._frontmatter_name(src / "SKILL.md") != name:
            raise LoomeError(f"--from {src}: SKILL.md frontmatter name must be {name!r}")
        dest = person / "skills" / name
        dest.mkdir(parents=True)
        for rel in files:
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src / rel, dest / rel, follow_symlinks=False)
    elif kind in ("hook", "rule"):
        if not src.is_file():
            raise LoomeError(f"--from {src}: not a file")
        dest = (person / "hooks" / name / src.name if kind == "hook"
                else person / "rules" / f"{name}.md")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
    elif kind == "connector":
        try:
            server = json.loads(args.server)
        except ValueError as exc:
            raise LoomeError(f"--server: invalid JSON ({exc})") from None
        mcp_config._check("--server", name, server)  # secrets by name only
        data = _connectors(person)
        data["servers"][name] = server
        (person / "connectors.json").write_bytes(dump_json(data))
    data = _manifest(person)
    data["extensions"][name] = entry
    _write_manifest(person, data)
    return f"added {kind} {name} to {person}"


def set_enabled(person: Path, name: str, on: bool) -> str:
    exts = extensions.collect(person)
    if name not in exts:
        raise LoomeError(f"no extension {name!r} in {person}")
    data = _manifest(person)
    entry = data["extensions"].setdefault(name, {"kind": exts[name]["kind"]})
    if on:
        entry.pop("enabled", None)
    else:
        entry["enabled"] = False
    _write_manifest(person, data)
    return f"{'enabled' if on else 'disabled'} {name}"


def remove(person: Path, name: str) -> str:
    exts = extensions.collect(person)
    if name not in exts:
        raise LoomeError(f"no extension {name!r} in {person}")
    kind = exts[name]["kind"]
    bin_ = resolve_state_root(user_scope())[0] / "ext-removed" / time.strftime("%Y%m%d-%H%M%S")
    moved = []
    for path in {"skill": [person / "skills" / name], "hook": [person / "hooks" / name],
                 "rule": [person / "rules" / f"{name}.md"]}.get(kind, []):
        if path.exists():
            dest = bin_ / path.relative_to(person)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), str(dest))
            moved.append(str(dest))
    if kind == "connector":
        data = _connectors(person)
        server = data["servers"].pop(name, None)
        bin_.mkdir(parents=True, exist_ok=True)
        (bin_ / f"connector-{name}.json").write_bytes(dump_json(server))
        (person / "connectors.json").write_bytes(dump_json(data))
        moved.append(str(bin_ / f"connector-{name}.json"))
    if kind == "external" and extensions.external_dir(user_scope().root, name).exists():
        moved.append(f"recovered checkout kept at {extensions.external_dir(user_scope().root, name)}")
    data = _manifest(person)
    if data["extensions"].pop(name, None) is not None:
        _write_manifest(person, data)
    return f"removed {kind} {name}" + (f" (moved to {', '.join(moved)})" if moved else "")


def _sync_change(scope, person: Path, paths: list[str], message: str, *,
                 no_push: bool, out) -> int:
    """Commit only the paths changed by this extension action and push to the env repo upstream."""
    committed, err = sync.commit(person, paths, message)
    if err:
        print(f"PROBLEM {person}: commit failed: {err}", file=out)
        return EXIT_PROBLEMS
    if committed:
        print(f"loome ext: committed in {person}", file=out)
    cfg = sync.settings(scope.root)
    if no_push:
        print("loome ext: not pushed (--no-push)", file=out)
        return EXIT_OK
    if not cfg["push"]:
        print("loome ext: not pushed (sync.push is false)", file=out)
        return EXIT_OK
    if not sync.upstream(person):
        print(f"loome ext: no upstream for {person}; committed locally "
              "(set one with `git push -u <remote> <branch>`)", file=out)
        return EXIT_OK
    head_before = sync.git(person, "rev-parse", "HEAD").stdout.strip()
    done, note = sync.push(person)
    if done:
        print(f"loome ext: pushed {person}: {note}", file=out)
        if sync.git(person, "rev-parse", "HEAD").stdout.strip() != head_before:
            ar = sync.auto_restore_person(scope.root, scope, person, allow_dirty=True, out=out)
            for n in ar["needs"]:
                print(f"NEEDS YOU {n}", file=out)
            if ar["needs"]:
                return restore.EXIT_BLOCKED
        return EXIT_OK
    if note.startswith("in step with"):
        print(f"loome ext: {person}: {note}", file=out)
        return EXIT_OK
    print(f"PROBLEM {person}: {note}", file=out)
    return EXIT_PROBLEMS


def listing(root: Path, as_json: bool, out) -> int:
    layer = extensions.person_dir(root)
    exts = extensions.collect(layer, root) if layer.is_dir() else {}
    rows = []
    for name, e in sorted(exts.items()):
        state = "on" if e["enabled"] else "off"
        if e["kind"] == "external" and e["enabled"]:
            why = extensions.external_state(root, name, e)
            state = f"missing ({why})" if why else "on"
        rows.append({"name": name, "kind": e["kind"], "state": state,
                     "hosts": e.get("hosts") or "all", "version": e.get("version")})
    if as_json:
        print(json.dumps({"person_on": extensions.person_on(root), "extensions": rows},
                         indent=2), file=out)
        return EXIT_OK
    if not extensions.person_on(root):
        owner = (extensions.environment(root).get("extensions") or {}).get("person") == "owner"
        print("note: this environment renders the person layer for no run"
              + ("; your skills load only in runs you trigger (local/owner-run.json)" if owner
                 else "; nothing is rendered"), file=out)
    for r in rows:
        hosts = r["hosts"] if r["hosts"] == "all" else ",".join(r["hosts"])
        print(f"{r['name']}\t{r['kind']}\t{r['state']}\thosts={hosts}", file=out)
    if not rows:
        print("no extensions", file=out)
    return EXIT_OK


def run(source: Path, args, out) -> int:
    scope = user_scope()
    if args.action == "list":
        return listing(scope.root, args.json, out)
    if args.action == "check":
        repo = Path(args.repo).resolve() if args.repo else extensions.git_toplevel(Path.cwd())
        skills = pointers.skills_in(scope.root) if scope.ledger.is_file() else []
        ids = [s.get("id") for s in pointers.load_specs(scope.root, scope) if s.get("kind") == "hook"]
        problems, warnings = extensions.check(scope, skills, ids, repo)
        for w in warnings:
            print(f"WARN    {w}", file=out)
        for p in problems:
            print(f"PROBLEM {p}", file=out)
        print(f"loome ext check: {len(problems)} problem(s), {len(warnings)} warning(s)", file=out)
        return EXIT_PROBLEMS if problems else EXIT_OK
    installer.check_source(source, scope)
    person = _person(args.person, scope.root)
    with sync.sync_lock(scope):
        return _mutate(source, scope, person, args, out)


def _mutate(source: Path, scope, person: Path, args, out) -> int:
    # Refuse before editing the env repo, not after (restore makes the same check).
    changed = restore.landed_changes(scope, person)
    if changed:
        raise LoomeError(f"{scope.root / 'user'} was changed after the last restore ("
                         + ", ".join(changed[:10]) + "); copy those changes into the env repo first")
    kind = getattr(args, "kind", None)
    if args.action == "remove":
        kind = extensions.collect(person).get(args.name, {}).get("kind")
    paths = _ext_paths(kind, args.name)
    if (person / ".git").exists():
        if sync._busy(person):
            raise LoomeError(f"{person}: resolve the pending Git operation before editing extensions")
        # An extension's manifest and connector file can hold unrelated work on the same path.
        status = sync.git(person, "status", "--porcelain", "--untracked-files=all", "--", *paths)
        if status.returncode:
            raise LoomeError(f"{person}: unable to check the extension paths before editing")
        if status.stdout:
            raise LoomeError(f"{person}: commit or stash the overlapping edits first: "
                             + status.stdout.strip())
    if args.action == "add":
        msg = add(source, person, args.kind, args.name, args)
        commit_msg = f"loome ext: add {args.kind} {args.name}"
    elif args.action in ("enable", "disable"):
        msg = set_enabled(person, args.name, args.action == "enable")
        commit_msg = f"loome ext: {args.action} {args.name}"
    else:
        msg = remove(person, args.name)
        commit_msg = f"loome ext: remove {args.name}"
    print(f"loome ext: {msg}", file=out)
    env = args.env or extensions.environment(scope.root).get("env") or "local"
    code = restore.run(source, env, person, [], None, out)
    if code not in (restore.EXIT_OK, restore.EXIT_MISSING):
        return code
    if not (person / ".git").exists():
        return code
    sync_code = _sync_change(scope, person, paths, commit_msg,
                             no_push=bool(getattr(args, "no_push", False)), out=out)
    return sync_code if sync_code != EXIT_OK else code


def add_parser(sub) -> None:
    p = sub.add_parser("ext", help="the user's own extensions (skills, hooks, rules, connectors, externals)")
    acts = p.add_subparsers(dest="action", required=True)
    q = acts.add_parser("list", help="list the user's extensions")
    q.add_argument("--json", action="store_true")
    q = acts.add_parser("check", help="check the user's extensions (here, or in --repo)")
    q.add_argument("--repo")
    q = acts.add_parser("add", help="add an extension to the env repo and render it")
    q.add_argument("kind", choices=extensions.KINDS)
    q.add_argument("name")
    q.add_argument("--from", dest="from_", metavar="PATH")
    q.add_argument("--event")
    q.add_argument("--matcher")
    q.add_argument("--timeout", type=int)
    q.add_argument("--server", metavar="JSON")
    q.add_argument("--git")
    q.add_argument("--ref")
    q.add_argument("--path")
    q.add_argument("--of", choices=extensions.EXTERNAL_OF)
    q.add_argument("--hosts")
    q.add_argument("--description")
    q.add_argument("--version")
    q.add_argument("--requires-command", action="append", default=[])
    q.add_argument("--requires-secret", action="append", default=[])
    for name in ("enable", "disable", "remove"):
        q = acts.add_parser(name)
        q.add_argument("name")
    for q in acts.choices.values():
        if q.prog.split()[-1] not in ("list", "check"):
            q.add_argument("--person", type=Path, help="the env repo checkout")
            q.add_argument("--env", help="environment to restore (default: the last one)")
            q.add_argument("--no-push", action="store_true",
                           help="commit in the env repo without pushing")
