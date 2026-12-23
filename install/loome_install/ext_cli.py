"""`loome ext`: manage the user's own extensions in their env repo.

    loome.py ext list [--json]
    loome.py ext check [--repo CLONE]
    loome.py ext add skill NAME --from DIR
    loome.py ext add hook NAME --from FILE --event EVENT [--matcher RE] [--timeout S]
    loome.py ext add rule NAME --from FILE.md
    loome.py ext add connector NAME --server JSON
    loome.py ext add external NAME --git URL --ref COMMIT [--path SUBDIR] [--of skill|rule]
    loome.py ext update NAME [--from PATH | --server JSON | --git URL --ref COMMIT | ...]
    loome.py ext enable|disable|remove NAME
    common: [--person DIR] [--env ENV] [--message MSG] [--no-push];
            add/update also [--hosts a,b] [--description T] [--version V]
            [--requires-command C ...] [--requires-secret NAME ...]

The env repo checkout is --person, or the one the last restore used. Changes
are written there, landed and rendered by a restore of the last environment
(default `local`) without clones, and then committed (only the paths this
action changed) and pushed to the env repo's upstream (skipped with --no-push,
sync.push=false, or no upstream). In-place `ext update NAME` (no --from,
--server, --git, or --ref) validates existing edits in the env repo, lands
them, commits, and pushes. `remove` moves the extension's files to
<state root>/ext-removed/ instead of deleting them. All `ext` commands run from
an installed copy (`~/.loome/install/loome.py`) as well as a loome source
checkout.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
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
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise LoomeError(f"connectors.json: invalid JSON ({exc})") from None
    if not isinstance(data, dict) or not isinstance(data.get("servers", {}), dict):
        raise LoomeError("connectors.json: must be an object with a 'servers' object")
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


def _skill_files(src: Path, label: str | None = None) -> set[str]:
    """Select files before copying them out of the source repository's ignore context."""
    who = label or f"--from {src}"
    files = set()
    for directory, dirs, names in os.walk(src):
        folder = Path(directory)
        if folder != src and ".git" in dirs + names:
            raise LoomeError(f"{who}: nested repository; import its skill separately")
        dirs[:] = [d for d in dirs if d != ".git"]
        if any((folder / n).is_symlink() for n in dirs + names):
            raise LoomeError(f"{who}: holds symlinks; copy their targets in instead")
        files.update(str((folder / n).relative_to(src)) for n in names if n != ".git")
    if any((p / ".git").exists() for p in (src, *src.parents)):
        proc = subprocess.run(["git", "-C", str(src), *SAFE_GIT_CONFIG, "check-ignore", "--no-index",
                               "-z", "--stdin"], input=b"".join(os.fsencode(f) + b"\0" for f in files),
                              capture_output=True, env=sync._clean_env())
        if proc.returncode not in (0, 1):
            raise LoomeError(f"{who}: cannot check source git ignores")
        files.difference_update(os.fsdecode(proc.stdout).split("\0"))
    if "SKILL.md" not in files:
        raise LoomeError(f"{who}: missing or ignored SKILL.md")
    return files


def _validate_skill_dir(src: Path, name: str, label: str | None = None) -> set[str]:
    who = label or f"--from {src}"
    if not src.is_dir():
        raise LoomeError(f"{who}: not a skill directory")
    files = _skill_files(src, label=who)
    if pointers._frontmatter_name(src / "SKILL.md") != name:
        raise LoomeError(f"{who}: SKILL.md frontmatter name must be {name!r}")
    kind = pointers._frontmatter_kind(src / "SKILL.md")
    if kind not in (None, "user"):
        raise LoomeError(f"{who}: SKILL.md metadata.loome-kind is {kind!r}; must be 'user' or omitted")
    return files


def _swap_skill_dir(src: Path, dest: Path, files: set[str]) -> None:
    if dest.exists() and src.resolve() == dest.resolve():
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{dest.name}.swap-", dir=dest.parent) as tmp_dir:
        staged = Path(tmp_dir) / "new"
        staged.mkdir()
        for rel in files:
            (staged / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src / rel, staged / rel, follow_symlinks=False)
        old = Path(tmp_dir) / "old"
        if dest.exists():
            dest.rename(old)
        try:
            staged.rename(dest)
        except Exception:
            if old.exists() and not dest.exists():
                old.rename(dest)
            raise


def _apply_metadata(entry: dict, kind: str, args, *, is_add: bool) -> None:
    for key in ("description", "version"):
        val = getattr(args, key)
        if is_add:
            if val:
                entry[key] = val
        elif val is not None:
            if val:
                entry[key] = val
            else:
                entry.pop(key, None)
    if args.hosts is not None:
        hosts = [h for h in args.hosts.split(",") if h]
        if hosts:
            entry["hosts"] = hosts
        elif not is_add:
            entry.pop("hosts", None)
    if is_add:
        req = {k: v for k, v in (("commands", args.requires_command),
                                 ("secrets", args.requires_secret)) if v}
        if req:
            entry["requires"] = req
    elif args.requires_command is not None or args.requires_secret is not None:
        req = dict(entry.get("requires") or {})
        for attr, key in (("requires_command", "commands"), ("requires_secret", "secrets")):
            val = getattr(args, attr)
            if val is not None:
                cleaned = [x for x in val if x]
                if cleaned:
                    req[key] = cleaned
                else:
                    req.pop(key, None)
        if req:
            entry["requires"] = req
        else:
            entry.pop("requires", None)
    if kind == "hook":
        if args.event is not None:
            entry["event"] = args.event
        if args.matcher is not None:
            if args.matcher:
                entry["matcher"] = args.matcher
            elif not is_add:
                entry.pop("matcher", None)
        if args.timeout is not None:
            entry["timeout"] = args.timeout
    if kind == "external":
        src_info = dict(entry.get("source") or {})
        if args.git is not None:
            src_info["git"] = args.git
        if args.ref is not None:
            src_info["ref"] = args.ref
        if args.path is not None:
            if args.path:
                src_info["path"] = args.path
            elif not is_add:
                src_info.pop("path", None)
        if src_info:
            entry["source"] = src_info
        if args.of is not None:
            entry["of"] = args.of
        elif is_add and "of" not in entry:
            entry["of"] = "skill"


def _check_update_flags(kind: str, args) -> None:
    if args.from_ is not None and kind not in ("skill", "hook", "rule"):
        raise LoomeError(f"ext update {kind} does not take --from")
    if args.server is not None and kind != "connector":
        raise LoomeError(f"ext update {kind} does not take --server")
    if any(getattr(args, a) is not None for a in ("git", "ref", "path", "of")) and kind != "external":
        raise LoomeError(f"ext update {kind} does not take --git/--ref/--path/--of")
    if any(getattr(args, a) is not None for a in ("event", "matcher", "timeout")) and kind != "hook":
        raise LoomeError(f"ext update {kind} does not take --event/--matcher/--timeout")


def add(source: Path, person: Path, kind: str, name: str, args) -> str:
    if not extensions.NAME_RE.match(name):
        raise LoomeError(f"{name!r}: names are lower-case letters, digits, '.', '_' or '-'")
    if name in _taken(source):
        raise LoomeError(f"{name!r}: a loome skill or hook already has this name")
    if name in extensions.collect(person):
        raise LoomeError(f"{name!r}: the env repo already has an extension with this name")
    entry = {"kind": kind}
    _apply_metadata(entry, kind, args, is_add=True)
    src = None
    if args.from_ is not None:
        if not args.from_.strip():
            raise LoomeError("--from must not be empty")
        src = Path(args.from_).expanduser().resolve()
    if kind in ("skill", "hook", "rule") and src is None:
        raise LoomeError(f"ext add {kind} needs --from")
    if kind == "hook":
        if not args.event:
            raise LoomeError("ext add hook needs --event")
        entry["run"] = src.name
    if kind == "external" and not (args.git and args.ref):
        raise LoomeError("ext add external needs --git and --ref")
    if kind == "connector" and not args.server:
        raise LoomeError("ext add connector needs --server '<JSON server definition>'")
    extensions.validate(name, entry)

    # Copy content (checked first, then written).
    if kind == "skill":
        if Path(args.from_).expanduser().is_symlink():
            raise LoomeError(f"--from {src}: expected a directory, not a symlink")
        files = _validate_skill_dir(src, name)
        _manifest(person)
        _swap_skill_dir(src, person / "skills" / name, files)
    elif kind in ("hook", "rule"):
        if Path(args.from_).expanduser().is_symlink():
            raise LoomeError(f"--from {src}: expected a file, not a symlink")
        if not src.is_file():
            raise LoomeError(f"--from {src}: not a file")
        _manifest(person)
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
        _manifest(person)
        data = _connectors(person)
        data["servers"][name] = server
        (person / "connectors.json").write_bytes(dump_json(data))
    data = _manifest(person)
    data["extensions"][name] = entry
    _write_manifest(person, data)
    return f"added {kind} {name} to {person}"


def update(source: Path, person: Path, name: str, args) -> str:
    """Validate and apply an in-place or replacement update to an existing extension."""
    exts = extensions.collect(person)
    if name not in exts:
        raise LoomeError(f"no extension {name!r} in {person}")
    if name in _taken(source):
        raise LoomeError(f"{name!r}: a loome skill or hook already has this name")
    kind = exts[name]["kind"]
    _check_update_flags(kind, args)
    data = _manifest(person)
    had_entry = name in data["extensions"]
    entry = dict(data["extensions"][name]) if had_entry else {"kind": kind}
    _apply_metadata(entry, kind, args, is_add=False)

    src = None
    files = None
    server = None
    old_run = None
    if kind == "skill":
        dest = person / "skills" / name
        if args.from_ is not None:
            if not args.from_.strip():
                raise LoomeError("--from must not be empty")
            raw = Path(args.from_).expanduser()
            if raw.is_symlink():
                raise LoomeError(f"--from {args.from_}: expected a directory, not a symlink")
            src = raw.resolve()
            files = _validate_skill_dir(src, name)
        else:
            if dest.is_symlink():
                raise LoomeError(f"{dest}: expected a directory, not a symlink")
            _validate_skill_dir(dest, name, label=str(dest))
    elif kind == "hook":
        if args.from_ is not None:
            if not args.from_.strip():
                raise LoomeError("--from must not be empty")
            raw = Path(args.from_).expanduser()
            if raw.is_symlink():
                raise LoomeError(f"--from {args.from_}: expected a file, not a symlink")
            src = raw.resolve()
            if not src.is_file():
                raise LoomeError(f"--from {src}: not a file")
            old_run = entry.get("run")
            entry["run"] = src.name
        else:
            run_name = entry.get("run")
            dest = person / "hooks" / name / str(run_name or "")
            if not run_name or dest.is_symlink() or not dest.is_file():
                raise LoomeError(f"{dest}: missing hook script")
    elif kind == "rule":
        dest = person / "rules" / f"{name}.md"
        if args.from_ is not None:
            if not args.from_.strip():
                raise LoomeError("--from must not be empty")
            raw = Path(args.from_).expanduser()
            if raw.is_symlink():
                raise LoomeError(f"--from {args.from_}: expected a file, not a symlink")
            src = raw.resolve()
            if not src.is_file():
                raise LoomeError(f"--from {src}: not a file")
        elif dest.is_symlink() or not dest.is_file():
            raise LoomeError(f"{dest}: missing rule file")
    elif kind == "connector":
        if args.server is not None:
            try:
                server = json.loads(args.server)
            except ValueError as exc:
                raise LoomeError(f"--server: invalid JSON ({exc})") from None
            mcp_config._check("--server", name, server)
        else:
            conn_data = _connectors(person)
            if name not in conn_data["servers"]:
                raise LoomeError(f"connectors.json: missing server {name!r}")
            mcp_config._check("connectors.json", name, conn_data["servers"][name])

    extensions.validate(name, entry)

    if kind == "skill" and src is not None:
        _swap_skill_dir(src, person / "skills" / name, files)
    elif kind == "hook" and src is not None:
        dest = person / "hooks" / name / src.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists() or src.resolve() != dest.resolve():
            shutil.copy2(src, dest)
        if old_run and old_run != src.name:
            (person / "hooks" / name / old_run).unlink(missing_ok=True)
    elif kind == "rule" and src is not None:
        dest = person / "rules" / f"{name}.md"
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists() or src.resolve() != dest.resolve():
            shutil.copy2(src, dest)
    elif kind == "connector" and server is not None:
        conn_data = _connectors(person)
        conn_data["servers"][name] = server
        (person / "connectors.json").write_bytes(dump_json(conn_data))

    if (had_entry and entry != data["extensions"][name]) or (not had_entry and entry != {"kind": kind}):
        data["extensions"][name] = entry
        _write_manifest(person, data)
    return f"updated {kind} {name} in {person}"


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


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


def _inside_dir(base: Path, target: Path) -> Path:
    resolved_base = base.resolve()
    resolved_target = (base / target).resolve() if not target.is_absolute() else target.resolve()
    if not resolved_target.is_relative_to(resolved_base) or resolved_target == resolved_base:
        raise LoomeError(f"{target}: path must stay inside {base}")
    return resolved_target


def _snapshot_paths(person: Path, paths: list[str], snap_dir: Path) -> dict[str, Path | None]:
    saved: dict[str, Path | None] = {}
    for rel in paths:
        src = _inside_dir(person, Path(rel))
        dst = _inside_dir(snap_dir, Path(rel))
        if src.is_dir() and not src.is_symlink():
            shutil.copytree(src, dst, symlinks=True)
            saved[rel] = dst
        elif src.is_file() or src.is_symlink():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst, follow_symlinks=False)
            saved[rel] = dst
        else:
            saved[rel] = None
    return saved


def _restore_paths(person: Path, saved: dict[str, Path | None]) -> None:
    for rel, snap in saved.items():
        target = _inside_dir(person, Path(rel))
        _remove_path(target)
        if snap is not None:
            target.parent.mkdir(parents=True, exist_ok=True)
            if snap.is_dir() and not snap.is_symlink():
                shutil.copytree(snap, target, symlinks=True)
            else:
                shutil.copy2(snap, target, follow_symlinks=False)


def remove(person: Path, name: str, bin_dir: Path | None = None) -> str:
    exts = extensions.collect(person)
    if name not in exts:
        raise LoomeError(f"no extension {name!r} in {person}")
    kind = exts[name]["kind"]
    bin_ = bin_dir or (resolve_state_root(user_scope())[0] / "ext-removed" / time.strftime("%Y%m%d-%H%M%S"))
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
    installed = source.resolve() == scope.root.resolve() and scope.ledger.is_file()
    if not installed:
        installer.check_source(source, scope)
    person = _person(args.person, scope.root)
    with sync.sync_lock(scope):
        return _mutate(source, scope, person, args, out, installed=installed)


def _shared_json_others(doc: dict, top_key: str, name: str) -> tuple[dict, dict]:
    """Split a shared JSON doc into non-container keys and other extensions' entries."""
    other_top = {k: v for k, v in doc.items() if k != top_key}
    section = doc.get(top_key)
    other_entries = ({k: v for k, v in section.items() if k != name}
                     if isinstance(section, dict) else {})
    return other_top, other_entries


def _check_shared_json_overlap(person: Path, rel: str, name: str, top_key: str) -> None:
    """In-place `ext update` may commit edits to `name`'s own entry, never unrelated entries."""
    st = sync.git(person, "status", "--porcelain", "--untracked-files=all", "--", rel)
    if st.returncode:
        raise LoomeError(f"{person}: unable to check {rel} before updating")
    if not st.stdout:
        return
    head = sync.git(person, "show", f"HEAD:{rel}")
    if head.returncode == 0:
        try:
            base_doc = json.loads(head.stdout)
        except ValueError as exc:
            raise LoomeError(f"{person}: HEAD:{rel} is invalid JSON ({exc})") from None
        if not isinstance(base_doc, dict):
            raise LoomeError(f"{person}: HEAD:{rel} must be a JSON object")
    else:
        base_doc = {}
    base_others = _shared_json_others(base_doc, top_key, name)

    candidates: list[tuple[str, str]] = []
    code_xy = st.stdout[:2]
    if code_xy[0] not in (" ", "?"):
        idx = sync.git(person, "show", f":{rel}")
        if idx.returncode == 0:
            candidates.append(("staged", idx.stdout))
        elif code_xy[0] == "D":
            candidates.append(("staged", "{}"))
    wt_path = person / rel
    if wt_path.is_file():
        candidates.append(("working tree", wt_path.read_text(encoding="utf-8")))
    elif wt_path.exists() or wt_path.is_symlink():
        raise LoomeError(f"{person}: {rel} is not a regular file")
    else:
        candidates.append(("working tree", "{}"))

    for label, raw in candidates:
        try:
            doc = json.loads(raw)
        except ValueError as exc:
            raise LoomeError(f"{person}: {rel} ({label}) is invalid JSON ({exc})") from None
        if not isinstance(doc, dict) or not isinstance(doc.get(top_key, {}), dict):
            raise LoomeError(f"{person}: {rel} ({label}) must be an object with '{top_key}'")
        if _shared_json_others(doc, top_key, name) != base_others:
            raise LoomeError(
                f"{person}: commit or stash the overlapping edits first: {rel} ({label}) "
                f"has changes outside {name!r}"
            )


def _mutate(source: Path, scope, person: Path, args, out, *, installed: bool = False) -> int:
    custom_msg = getattr(args, "message", None)
    if custom_msg is not None and not custom_msg.strip():
        raise LoomeError("--message must not be empty")
    if not extensions.NAME_RE.match(args.name or ""):
        raise LoomeError(f"{args.name!r}: names are lower-case letters, digits, '.', '_' or '-'")
    env = args.env or extensions.environment(scope.root).get("env") or "local"
    restore.environment(source, env, person)
    restore.check_person(person)
    # Refuse before editing the env repo, not after (restore makes the same check).
    changed = restore.landed_changes(scope, person, automatic=installed)
    if changed:
        raise LoomeError(f"{scope.root / 'user'} was changed after the last restore ("
                         + ", ".join(changed[:10]) + "); copy those changes into the env repo first")
    kind = getattr(args, "kind", None)
    if args.action in ("update", "remove"):
        kind = extensions.collect(person).get(args.name, {}).get("kind")
    paths = _ext_paths(kind, args.name)
    is_replacement = args.action == "update" and any(
        getattr(args, attr, None) is not None for attr in ("from_", "server", "git", "ref")
    )
    has_metadata_flags = args.action == "update" and any(
        getattr(args, attr, None) is not None
        for attr in ("description", "version", "hosts", "requires_command",
                     "requires_secret", "event", "matcher", "timeout", "path", "of")
    )
    check_overlap = args.action != "update" or is_replacement
    if (person / ".git").exists():
        if sync._busy(person):
            raise LoomeError(f"{person}: resolve the pending Git operation before editing extensions")
        # An extension's manifest and connector file can hold unrelated work on the same path;
        # in-place `ext update` allows uncommitted edits on the extension's own paths/entry only.
        if check_overlap:
            status = sync.git(person, "status", "--porcelain", "--untracked-files=all", "--", *paths)
            if status.returncode:
                raise LoomeError(f"{person}: unable to check the extension paths before editing")
            if status.stdout:
                raise LoomeError(f"{person}: commit or stash the overlapping edits first: "
                                 + status.stdout.strip())
        else:
            _check_shared_json_overlap(person, extensions.MANIFEST, args.name, "extensions")
            if kind == "connector":
                _check_shared_json_overlap(person, "connectors.json", args.name, "servers")

    # Non-replacement `ext update` snapshots only extensions.json so user-edited extension files
    # stay intact while metadata edits are still rolled back cleanly if restore fails.
    snap_paths = paths if (args.action != "update" or is_replacement) else [extensions.MANIFEST]
    remove_bin = (resolve_state_root(scope)[0] / "ext-removed"
                  / f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}-{os.urandom(2).hex()}"
                  if args.action == "remove" else None)
    with tempfile.TemporaryDirectory(prefix="loome-ext-snap-") as snap_dir:
        saved = _snapshot_paths(person, snap_paths, Path(snap_dir))

        def rollback() -> None:
            _restore_paths(person, saved)
            if remove_bin is not None and remove_bin.exists():
                shutil.rmtree(remove_bin)

        try:
            if args.action == "add":
                msg = add(source, person, args.kind, args.name, args)
                default_msg = f"loome ext: add {args.kind} {args.name}"
            elif args.action == "update":
                msg = update(source, person, args.name, args)
                default_msg = f"loome ext: update {kind} {args.name}"
            elif args.action in ("enable", "disable"):
                msg = set_enabled(person, args.name, args.action == "enable")
                default_msg = f"loome ext: {args.action} {args.name}"
            else:
                msg = remove(person, args.name, bin_dir=remove_bin)
                default_msg = f"loome ext: remove {args.name}"
            commit_msg = custom_msg.strip() if custom_msg is not None else default_msg
            print(f"loome ext: {msg}", file=out)
            if installed:
                code, issues, missing = restore.apply_person(scope, env, person)
                for issue in issues:
                    label = "CONFLICT" if code == restore.EXIT_BLOCKED else "PROBLEM"
                    print(f"{label} {issue}", file=out)
                for name_ in missing:
                    print(f"MISSING secret {name_} (add it to ~/.loome/secrets.env or a configured store)",
                          file=out)
                if code == restore.EXIT_OK:
                    print("loome restore: ok", file=out)
                elif code == restore.EXIT_BLOCKED:
                    rollback()
                    next_cmd = (f"python3 ~/.loome/install/loome.py ext {args.action} {args.name}"
                                if args.action in ("enable", "disable", "remove")
                                else f"python3 ~/.loome/install/loome.py ext update {args.name}"
                                if args.action == "update" and not is_replacement and not has_metadata_flags
                                else "the command")
                    print(f"loome ext: restore blocked by conflict(s) above; env repo changes were "
                          f"rolled back where safe — resolve the conflict(s), then rerun {next_cmd}",
                          file=out)
                elif code != restore.EXIT_MISSING:
                    rollback()
                    print(f"loome ext: restore failed (exit {code}); nothing committed or pushed", file=out)
            else:
                code = restore.run(source, env, person, [], None, out)
                if code not in (restore.EXIT_OK, restore.EXIT_MISSING):
                    rollback()
        except Exception:
            rollback()
            raise
        if code not in (restore.EXIT_OK, restore.EXIT_MISSING):
            return code
    if not (person / ".git").exists():
        return code
    sync_code = _sync_change(scope, person, paths, commit_msg,
                             no_push=bool(getattr(args, "no_push", False)), out=out)
    return sync_code if sync_code != EXIT_OK else code


def _add_extension_option_args(q, *, is_add: bool) -> None:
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
    default = [] if is_add else None
    q.add_argument("--requires-command", action="append", default=default)
    q.add_argument("--requires-secret", action="append", default=default)


def add_parser(sub) -> None:
    exit_epilog = ("Exit codes: 0 ok/no-op, 1 conflict/blocked/push failed, "
                   "2 invalid input or cannot run (nothing changed), 3 missing secret(s).")
    p = sub.add_parser("ext",
                       help="the user's own extensions (skills, hooks, rules, connectors, externals)",
                       description="Manage user extensions in the env repo, restore locally, commit, and push.",
                       epilog=exit_epilog)
    acts = p.add_subparsers(dest="action", required=True)
    q = acts.add_parser("list", help="list the user's extensions",
                        epilog="Exit codes: 0 ok, 2 invalid input.")
    q.add_argument("--json", action="store_true")
    q = acts.add_parser("check", help="check the user's extensions (here, or in --repo)",
                        epilog="Exit codes: 0 healthy, 1 problems found, 2 invalid input.")
    q.add_argument("--repo")
    q = acts.add_parser("add", help="add an extension to the env repo and render it", epilog=exit_epilog)
    q.add_argument("kind", choices=extensions.KINDS)
    q.add_argument("name")
    _add_extension_option_args(q, is_add=True)
    q = acts.add_parser("update",
                        help="validate/update an extension in the env repo, restore, commit and push",
                        epilog=exit_epilog)
    q.add_argument("name")
    _add_extension_option_args(q, is_add=False)
    for name in ("enable", "disable", "remove"):
        q = acts.add_parser(name, epilog=exit_epilog)
        q.add_argument("name")
    for q in acts.choices.values():
        if q.prog.split()[-1] not in ("list", "check"):
            q.add_argument("--person", type=Path, help="the env repo checkout")
            q.add_argument("--env", help="environment to restore (default: the last one)")
            q.add_argument("--message", "-m",
                           help="commit message in the env repo (default: loome ext: <action> ...)")
            q.add_argument("--no-push", action="store_true",
                           help="commit in the env repo without pushing")
