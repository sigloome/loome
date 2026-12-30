"""restore: rebuild a working environment from its layers in the current HOME.

    loome.py restore --env ENV [--person DIR] [--repo CLONE ...] [--stub-connectors DIR]

Layers (docs/decisions.md 2026-11-28, config layers): loome < project < person <
environment < machine. What restore does, in order:

 1. Check every input first; nothing is written when one is invalid (exit 2).
 2. Person layer: copy DIR (a checkout of the private env repo) to ~/.loome/user/
    (no symlinks allowed); without --person an existing ~/.loome/user/ is used.
    Its parts: connectors.json, skills/<name>/SKILL.md, environments/<env>.json,
    and the user's extensions (extensions.json, hooks/, rules/; extensions.py).
    If the landed copy was changed by hand since the last restore, restore
    refuses and names the files, so they reach the env repo first.
 3. User level: write ~/.loome/config/connectors.json from the person's
    connectors (marked "generated_by": "loome restore"; a hand-written file is
    never overwritten), then run a user install, which renders the host files and
    links the user's skills.
 4. Each clone: project connectors (its .loome/config/connectors.json, with a
    person connector of the same name replacing the project's) are rendered into
    the clone's host files with this install's launcher; the adapters trust the
    clone (machine layer); retention pointers are applied. A clone with its own
    repo install is installed with `install --repo` instead, as committed.
 5. Secrets: the names every rendered connector needs are looked up (values are
    never read out); missing names are listed.

The environment profile (core/environments/<env>.json, overridden by the person's
environments/<env>.json) chooses which connectors are on, adds permission rules
(merged with the profile's own) and sets the security posture (posture.py; the
user install renders it). With "extensions": {"person": "owner"} (the bot) the
person's skills are not rendered for every run; restore lists them in
<user install>/local/owner-run.json for the runs the owner triggers. --stub-connectors
replaces every connector loome renders by the stub server (stub_mcp.py) and adds
one per fixture DIR/<name>.json; servers loome does not manage (the user's own
entries in a host file) are left as they are.

Restored clones are listed in <user install>/local/restored-clones.json, so a
user uninstall can take loome's connectors and retention pointers out of them
first (teardown()); their filter would otherwise point at a removed install.

Exit codes: 0 done; 1 something was blocked (conflicts listed, the rest done);
2 cannot run (bad input, nothing changed); 3 done but secrets are missing.
"""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path

from . import (extensions, installer, mcp_config, permissions, pointers, posture, projectcfg, retention,
               secrets, sync)
from .common import (
    CONFIG_FILE,
    CONFIG_NAME,
    LEDGER_NAME,
    LOCAL_NAME,
    LOOME_DIRNAME,
    USER_NAME,
    LoomeError,
    Scope,
    dump_json,
    sha256_file,
    git,
    repo_root,
    resolve_state_root,
    safe_git,
    user_scope,
)

EXIT_OK, EXIT_BLOCKED, EXIT_ERROR, EXIT_MISSING = 0, 1, 2, 3
ENV_DIR = "core/environments"
GENERATED = "loome restore"
STUB_LOG = "stub-calls.jsonl"
CLONES = "restored-clones.json"
PERSON_PARTS = {"connectors.json", "skills", "environments", "README.md", ".git", ".gitignore",
                extensions.MANIFEST, "hooks", "rules", "intake-rules.json", "public-hygiene.json",
                "records.loome.jsonl", "callbacks"}
NOT_LANDED = (".git", "records.loome.jsonl", "callbacks")  # user records & callback state go to state_root (loome sync), not the install
LANDED = "person-landed.json"  # in the user install's local/: hashes of what restore landed
OWNER_RUN = "owner-run.json"  # in the user install's local/: the owner's skills, for owner runs
PERSON_MODES = (True, False, "owner")


def _ignore_person_top_level(person_root: Path):
    """Ignore `.git` anywhere and `NOT_LANDED` entries only at the root of `person_root`."""
    root_resolved = person_root.resolve()

    def _ignore(dirpath: str, names: list[str]) -> list[str]:
        ignored = [n for n in names if n == ".git"]
        if Path(dirpath).resolve() == root_resolved:
            ignored.extend(n for n in names if n in NOT_LANDED and n not in ignored)
        return ignored

    return _ignore


def _hashes(tree: Path) -> dict:
    return {p.relative_to(tree).as_posix(): sha256_file(p) for p in sorted(tree.rglob("*"))
            if p.is_file() and ".git" not in p.relative_to(tree).parts}


def landed_changes(user: Scope, person: Path, *, automatic: bool = False) -> list[str]:
    """Files in the landed person layer that were added or changed after restore
    landed it. With no record (landed before this check existed) only files the
    incoming copy does not have count, since the env repo may have moved on."""
    landed = user.root / USER_NAME
    if not landed.is_dir() and not automatic:
        return []
    now = _hashes(landed)
    try:
        before = json.loads((user.root / LOCAL_NAME / LANDED).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        incoming = _hashes(person)
        return sorted(r for r in now if r not in incoming or (automatic and now[r] != incoming[r]))
    # Automatic refresh must also respect files the owner deliberately deleted.
    keys = now.keys() | before.keys() if automatic else now.keys()
    return sorted(r for r in keys if now.get(r) != before.get(r))


def _record(user: Scope, env: str, prof: dict, person: Path | None, central: Path | None = None) -> None:
    local = user.root / LOCAL_NAME
    local.mkdir(parents=True, exist_ok=True)
    landed = user.root / USER_NAME
    if person is not None and landed.is_dir():
        # Only what restore itself just landed counts as approved content.
        (local / LANDED).write_bytes(dump_json(_hashes(landed)))
    prev = extensions.environment(user.root)
    mode = (prof.get("extensions") or {}).get("person", True)
    data = {"env": env, "extensions": {"person": mode}}
    if prof.get("permissions"):
        # Read by the user install's permission rendering (permissions.environment_policy).
        data["permissions"] = prof["permissions"]
    if prof.get("posture"):
        # Read by the user install's posture rendering (pointers.posture_records).
        data["posture"] = prof["posture"]
    if prof.get("hosts") and env == posture.LOOSEN_ENV:
        # The user's own host settings and hooks (pointers.host_records).
        data["hosts"] = prof["hosts"]
    if prof.get("delivery"):
        # Person-layer delivery settings (e.g. delivery.pipeline.{stages, sessions}).
        data["delivery"] = prof["delivery"]
    if env == posture.LOOSEN_ENV:
        # A host sandbox may make this a writable root (Codex); its parent is not, so the
        # store could not create it from inside the sandbox.
        (resolve_state_root(user)[0] / "data").mkdir(parents=True, exist_ok=True)
    owner = local / OWNER_RUN
    if mode == "owner":
        skills = {n: str(e["path"]) for n, e in sorted(extensions.collect(landed, user.root).items())
                  if e["kind"] == "skill" and e["enabled"] and (e["path"] / "SKILL.md").is_file()} \
            if landed.is_dir() else {}
        # The deployment adds these to the runs the owner triggers, and to no others.
        owner.write_bytes(dump_json({"skills": skills}))
    elif owner.is_file():
        owner.unlink()
    if person is not None or prev.get("person_dir"):
        data["person_dir"] = str(person) if person is not None else prev["person_dir"]
    if central is not None or prev.get("central_dir"):
        data["central_dir"] = str(central) if central is not None else prev["central_dir"]
    if prev.get("central_slug") and (central is None or str(central) == prev.get("central_dir")):
        data["central_slug"] = prev["central_slug"]
    (local / extensions.ENVIRONMENT_FILE).write_bytes(dump_json(data))


# --- inputs -------------------------------------------------------------------


def environment(source: Path, name: str, person: Path | None) -> dict:
    """The environment profile: loome's default, then the person's override (whole keys)."""
    path = source / ENV_DIR / f"{name}.json"
    if not path.is_file():
        known = sorted(p.stem for p in (source / ENV_DIR).glob("*.json"))
        raise LoomeError(f"unknown environment {name!r} (known: {', '.join(known)})")
    prof = json.loads(path.read_text(encoding="utf-8"))
    if person is not None:
        own = person / "environments" / f"{name}.json"
        if own.is_file():
            try:
                extra = json.loads(own.read_text(encoding="utf-8"))
            except ValueError as exc:
                raise LoomeError(f"{own}: invalid JSON ({exc})") from None
            if not isinstance(extra, dict):
                raise LoomeError(f"{own}: must be an object")
            if name != posture.LOOSEN_ENV:
                _only_tightens(prof, extra, own)
            for k, v in extra.items():
                if k == "permissions" and prof.get(k) is not None and v is not None:
                    # Rules add to the profile's own (lists are a union; deny still wins).
                    prof[k] = permissions.merge(
                        permissions.check(prof[k], f"environment {name} permissions"),
                        permissions.check(v, f"{own} permissions"))
                elif k == "posture" and isinstance(prof.get(k), dict) and isinstance(v, dict):
                    prof[k] = {**prof[k], **v}
                elif k == "delivery" and isinstance(prof.get(k), dict) and isinstance(v, dict):
                    prof[k] = {**prof[k], **v}
                else:
                    prof[k] = v  # any other key replaces the profile's whole key
    if prof.get("delivery") is not None:
        if not isinstance(prof["delivery"], dict):
            raise LoomeError(f"environment {name}: 'delivery' must be an object")
        if "pipeline" in prof["delivery"]:
            _check_person_pipeline(source, prof["delivery"]["pipeline"], name)
    if prof.get("permissions") is not None:
        permissions.check(prof["permissions"], f"environment {name} permissions")
    prof["posture"] = posture.check(prof.get("posture"), name)
    check_hosts(prof.get("hosts"), name, source)
    enabled = prof.get("enabled")
    if enabled is not None and not (isinstance(enabled, list)
                                    and all(isinstance(n, str) for n in enabled)):
        raise LoomeError(f"environment {name}: 'enabled' must be a list of connector names")
    return prof


def _check_person_pipeline(source: Path, pipe, name: str) -> None:
    """Validate person-layer delivery.pipeline before restore writes anything."""
    import importlib.util  # noqa: PLC0415
    path = source / "core" / "delivery-workflow" / "pipeline.py"
    if not path.is_file():
        return
    spec = importlib.util.spec_from_file_location("loome_restore_pipeline", path)
    if spec is None or spec.loader is None:
        return
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    errs = mod.validate_person(pipe, env_name=name)
    if errs:
        raise LoomeError(f"environment {name}: {'; '.join(errs)}")


def check_hosts(hosts, name: str, source: Path) -> None:
    """`hosts`: the user's own host settings and hooks, per adapter, as `migrate user` recorded
    them ({"<adapter>": {"hooks": [{"event", "group"}], "settings": {...}}}), and this host's own
    `permission_mode` and `sandbox` in place of the shared posture's; `local` only."""
    if hosts is None:
        return
    if name != posture.LOOSEN_ENV:
        raise LoomeError(f"environment {name}: 'hosts' (the user's own host settings and hooks) "
                         f"is only for {posture.LOOSEN_ENV!r}")
    ok = isinstance(hosts, dict) and all(
        isinstance(h, dict) and set(h) <= {"hooks", "settings", *posture.HOST_KEYS}
        and isinstance(h.get("settings", {}), dict)
        and isinstance(h.get("hooks", []), list)
        and all(isinstance(k, dict) and isinstance(k.get("event"), str)
                and isinstance(k.get("group"), dict) for k in h.get("hooks", []))
        for h in hosts.values())
    if not ok:
        raise LoomeError(f"environment {name}: 'hosts' must be {{\"<adapter>\": {{\"hooks\": "
                         "[{\"event\": …, \"group\": {…}}], \"settings\": {…}, \"permission_mode\": …, \"sandbox\": …}}}")
    own = {h: posture.host_values(v, f"environment {name}: hosts.{h}") for h, v in hosts.items()}
    known = {Path(s["declared_by"]).name for s in pointers.load_specs(source, user_scope())
             if s["kind"] == "posture-host"} if any(own.values()) else set()
    for host, values in own.items():
        if values and host not in known:
            raise LoomeError(f"environment {name}: hosts.{host} sets {', '.join(values)}, but only "
                             f"{', '.join(sorted(known))} can have their own")


_PERSON_RANK = {False: 0, "owner": 1, True: 2}  # how much of the person layer a run gets


def _only_tightens(prof: dict, extra: dict, own: Path) -> None:
    """Outside `local` the person's profile may only tighten (docs/decisions.md 2026-11-28:
    only an environment profile loosens the posture, and only `local`; other layers tighten)."""
    why = [k for k in ("permissions", "posture", "connectors", "extensions", "delivery")
           if k in extra and not isinstance(extra[k], dict)]  # null would drop the base's key
    if "hosts" in extra:
        why.append("hosts")  # the user's own hooks and host settings run code or loosen
    rules = extra.get("permissions")
    if isinstance(rules, dict):
        why += [f"{s}.allow" for s in permissions.SECTIONS
                if isinstance(rules.get(s), dict) and rules[s].get("allow")]
    if "extensions" in extra:
        base = (prof.get("extensions") or {}).get("person", True)
        new = extra["extensions"].get("person", True) if isinstance(extra["extensions"], dict) else None
        if not isinstance(new, (bool, str)) or new not in _PERSON_RANK \
                or _PERSON_RANK[new] > _PERSON_RANK.get(base, 2):
            why.append("extensions.person")
    if isinstance(extra.get("connectors"), dict):
        # The person's key replaces the base's, and a missing flag means on: check every base flag.
        conn, base = extra["connectors"], prof.get("connectors") or {}
        why += [f"connectors.{k}" for k, v in base.items()
                if v is False and conn.get(k, True) is not False]
    base_on = prof.get("enabled")
    if "enabled" in extra and base_on is not None and (
            extra["enabled"] is None or not set(extra["enabled"] or []) <= set(base_on)):
        why.append("enabled")
    if why:
        raise LoomeError(f"{own}: {', '.join(why)} would loosen this environment; outside "
                         f"{posture.LOOSEN_ENV!r} the person layer may only tighten it (ask/deny "
                         "rules, fewer connectors or extensions)")


def check_extension_names(source: Path, user: Scope, layer: Path) -> None:
    """Extension names may not take a loome skill name or a loome hook id."""
    exts = extensions.collect(layer, user.root)
    taken = {Path(s).name for s in pointers.skills_in(source)}
    taken |= {s.get("id") for s in pointers.load_specs(source, user) if s.get("kind") == "hook"}
    clash = sorted(n for n in exts if n in taken)
    if clash:
        raise LoomeError(f"person layer: {', '.join(clash)}: a loome skill or hook already "
                         "has this name; rename the extension")
    for name, e in exts.items():
        if e["kind"] == "hook" and not e["path"].is_file():
            raise LoomeError(f"person layer: hook {name}: hooks/{name}/{e['run']} is missing")


def check_person(person: Path) -> None:
    """The person layer is copied into the install: refuse links and unknown parts."""
    if not person.is_dir():
        raise LoomeError(f"--person {person}: not a directory")
    for path in sorted(person.rglob("*")):
        if ".git" in path.relative_to(person).parts:
            continue
        if path.is_symlink():
            raise LoomeError(f"--person: {path.relative_to(person)} is a symlink; "
                             "the person layer must hold its own files")
    extra = sorted(p.name for p in person.iterdir() if p.name not in PERSON_PARTS)
    if extra:
        raise LoomeError(f"--person: unknown entries {', '.join(extra)} "
                         f"(allowed: {', '.join(sorted(PERSON_PARTS - {'.git', '.gitignore'}))})")


def _filter(servers: dict, prof: dict, level: str) -> dict:
    if not prof.get("connectors", {}).get(level, True):
        return {}
    enabled = prof.get("enabled")
    return {n: d for n, d in servers.items() if enabled is None or n in enabled}


def stub_servers(servers: dict, stubs: Path, root: Path, log: Path, add_fixtures: bool) -> dict:
    """Every server replaced by the stub; with add_fixtures, one more per fixture file."""
    names = set(servers)
    if add_fixtures:
        names |= {p.stem for p in stubs.glob("*.json")}
    out = {}
    for name in sorted(names):
        args = [str(root / "install" / "loome.py"), "stub-mcp", "--name", name, "--log", str(log)]
        fixture = stubs / f"{name}.json"
        if fixture.is_file():
            args += ["--fixture", str(fixture)]
        out[name] = {"command": "python3", "args": args}
    return out


# --- clone projection -----------------------------------------------------------


def project_clone(source: Path, user: Scope, clone: Path, servers: dict,
                  policy: dict | None = None, *, skip_tracked: bool = False,
                  skipped_out: list[str] | None = None) -> tuple[list, list, int]:
    """Render a clone's connectors (with the user install's launcher) and its project
    permission rules (into clone-local host files, see pointers.clone_permissions).

    Returns (conflicts, rendered connector names, rendered permission records). Same
    rules as install: loome's own entries are recognised and rewritten; anything
    else in the way is a conflict, and then nothing in this clone is changed. When
    `skip_tracked` is True, git-tracked host files are skipped (recorded in
    `skipped_out` if provided) instead of blocking projection for remaining hosts.
    """
    scope = Scope("repo", clone, user.root)
    pscope = pointers.clone_scope(user, clone)
    pwant, pfound = pointers.clone_permissions(source, pscope, policy or permissions.empty())
    found = pointers.connector_records(scope, [source, user.root])
    want = pointers.connector_desired(source, scope, servers)
    want_keys = {pointers.key(r) for r in want}
    unchanged = {pointers.key(r) for r in found} & want_keys
    removes = [r for r in found if pointers.key(r) not in unchanged]
    writes = [r for r in want if pointers.key(r) not in unchanged]
    # Rules already in place stay where they are (a re-run leaves the files byte-identical).
    pkeys = {pointers.key(r) for r in pwant} & {pointers.key(r) for r in pfound}
    premoves = [r for r in pfound if pointers.key(r) not in pkeys]
    pwrites = [r for r in pwant if pointers.key(r) not in pkeys]
    tracked = {p for p in safe_git(clone, "ls-files", "-z", check=False).stdout.split("\0") if p}
    if skip_tracked:
        tracked_host_files = sorted({r["file"] for r in want + pwant + found + pfound} & tracked)
        skip_set = set(tracked_host_files)
        writes = [r for r in writes if r["file"] not in skip_set]
        pwrites = [r for r in pwrites if r["file"] not in skip_set]
        removes = [r for r in removes if r["file"] not in skip_set]
        premoves = [r for r in premoves if r["file"] not in skip_set]
        want_kept = [r for r in want if r["file"] not in skip_set]
        pwant_kept = [r for r in pwant if r["file"] not in skip_set]
        conflicts = []
    else:
        tracked_host_files = sorted({r["file"] for r in writes + pwrites + removes + premoves} & tracked)
        want_kept = want
        pwant_kept = pwant
        # Neither written nor edited nor deleted: a tracked file would become a change to commit.
        conflicts = [f"{f} is tracked by git; loome writes machine-local entries into it, so it "
                     "must not be committed (untrack it first)"
                     for f in tracked_host_files]
    freed = pointers.freed_slots(removes)
    pfreed = pointers.freed_slots(premoves)
    conflicts += [why for why in (pointers.blocker(scope, r, freed) for r in writes) if why]
    conflicts += [why for why in (pointers.blocker(pscope, r, pfreed) for r in pwrites) if why]
    conflicts += [why for why in (pointers.unremovable(scope, r) for r in removes) if why]
    wanted_at = {(r["file"], tuple(r["path"])): r for r in want}
    for rec in removes:
        other = wanted_at.get((rec["file"], tuple(rec["path"])))
        extra = pointers.extra_keys(rec["value"], other["value"]) if other else []
        if extra:
            conflicts.append(f"{clone}/{rec['file']} {'.'.join(rec['path'])}: has keys loome "
                             f"does not write ({', '.join(extra)})")
    conflicts += [why for _f, why in pointers.toml_result_problems(scope, removes, writes)]
    if conflicts:
        return [f"{clone}: {c}" for c in conflicts], [], 0
    for rec in removes:
        pointers.remove(scope, rec)
    for rec in writes:
        pointers.apply(scope, rec)
    if pwant_kept or premoves:
        pscope.root.mkdir(parents=True, exist_ok=True)
    for rec in premoves:
        pointers.remove(pscope, rec)
    for rec in pwrites:
        pointers.apply(pscope, rec)
    if not pwant_kept and pscope.root.is_dir() and not any(pscope.root.iterdir()):
        pscope.root.rmdir()
    if skip_tracked and skipped_out is not None:
        seen = set(skipped_out)
        skipped_out.extend(f for f in tracked_host_files if f not in seen)
    rendered_names = sorted(servers) if want_kept else []
    return [], rendered_names, len(pwant_kept)


def clone_policy(policy: dict, servers: dict) -> tuple[dict, list[str]]:
    """The part of a project's permission policy restore renders into a clone.

    Only an environment profile may loosen the security posture, and a clone is a
    repo the user may not control: its ask and deny rules (stricter) and allows
    for tools of the connectors restore rendered for it go in; its command allows
    and other tool allows do not. Returns (policy, skipped rules as text).
    """
    out = permissions.empty()
    for section in permissions.SECTIONS:
        for decision in ("ask", "deny"):
            out[section][decision] = list(policy[section][decision])
    out["tools"]["allow"] = [t for t in policy["tools"]["allow"] if t[0] in servers]
    skipped = [" ".join(w) for w in policy["commands"]["allow"]]
    skipped += [f"{s}/{t}" for s, t in policy["tools"]["allow"] if s not in servers]
    skipped += [f"{verb} {pattern}" for verb, pattern in policy["files"]["allow"]]
    return out, skipped


def retention_override(source: Path, user: Scope, prof: dict | None = None) -> dict:
    """Lower-only retention overrides: the person's environment profile, then the machine layer.

    `prof` is the profile restore has just loaded; elsewhere it is read from the landed person
    layer for the environment the last restore applied.
    """
    if prof is None:
        env = extensions.environment(user.root).get("env")
        landed = user.root / USER_NAME
        prof = environment(source, env, landed if landed.is_dir() else None) if env else {}
    machine = user.root / CONFIG_FILE
    cfg = {}
    if machine.is_file():
        try:
            cfg = json.loads(machine.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise LoomeError(f"{machine}: invalid JSON ({exc})") from None
    layers = [("environment profile", prof.get("retention")),
              (str(machine), cfg.get("retention") if isinstance(cfg, dict) else None)]
    return retention.merge_overrides(layers)


def managed_clone(user: Scope, root: Path) -> bool:
    """Whether retention applies to this repo: a restored clone, or a repo whose own install
    has had retention applied (a plain repo install writes no retention pointers)."""
    if str(root) in _clones(user):
        return True
    return ((root / LOOME_DIRNAME / LEDGER_NAME).is_file()
            and bool(retention.safe_git(root, "config", "--get", "filter.loome.clean", check=False).strip()))


def retention_problems(source: Path, user: Scope, root: Path) -> list[str] | None:
    """`retention.check` for a managed repo with the layered modes; None when it is not managed."""
    if not managed_clone(user, root):
        return None
    modes = retention.project_modes(root, retention_override(source, user))
    return retention.check(root, modes, host_files=clone_host_files(source, user, root))


def clone_host_files(source: Path, user: Scope, clone: Path) -> list[str]:
    """Every host file restore may generate in a clone (kept out of commits by retention)."""
    return sorted(set(pointers.connector_files(source, Scope("repo", clone, user.root)))
                  | set(pointers.clone_permission_files(source, pointers.clone_scope(user, clone))))


def trust_clone(source: Path, user: Scope, clone: Path, names: list[str]) -> list[str]:
    """Ask every adapter with a trust_project() to trust the clone (machine layer)."""
    notes = []
    for _pkg, mod in pointers.adapter_modules(source, user):
        if mod is not None and hasattr(mod, "trust_project"):
            notes += mod.trust_project(str(clone), names, pointers.adapter_context(user))
    return notes


def _remember(user: Scope, clone: Path) -> None:
    path = user.local / CLONES
    # Prune deleted clones/ephemeral worktrees so restored-clones.json does not grow unboundedly.
    known = [c for c in _clones(user) if (Path(c) / ".git").exists()]
    if str(clone) not in known:
        known.append(str(clone))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(dump_json({"clones": sorted(known)}))


def _clones(user: Scope) -> list[str]:
    try:
        return list(json.loads((user.local / CLONES).read_text(encoding="utf-8"))["clones"])
    except (OSError, ValueError, KeyError, TypeError):
        return []


def teardown(source: Path, user: Scope, out) -> int:
    """Before a user uninstall: take loome's connectors, retention pointers, sync hooks, and
    data merge driver out of every clone restore projected into (and the env repo when
    everything clears). Returns the number of clones left with conflicts."""
    left = 0
    for name in _clones(user):
        clone = Path(name)
        if not (clone / ".git").exists() or (clone / LOOME_DIRNAME / LEDGER_NAME).is_file():
            continue
        conflicts, _names, _rules = project_clone(source, user, clone, {})
        for c in conflicts:
            print(f"CONFLICT {c}", file=out)
        left += bool(conflicts)
        retention.remove(clone)
        hooks_removed = sync.remove_hooks(clone)
        driver_removed = sync.remove_merge_driver(source, clone)
        parts = ["retention pointers removed"]
        if hooks_removed:
            parts.append("sync hooks removed")
        if driver_removed:
            parts.append("merge driver removed")
        if not conflicts:
            parts.append("loome connectors removed")
        print(f"clone {clone}: {', '.join(parts)}", file=out)
    if not left:
        env_dir = sync.env_repo(user)
        if env_dir is not None:
            hooks_removed = sync.remove_hooks(env_dir)
            driver_removed = sync.remove_merge_driver(source, env_dir)
            parts = []
            if hooks_removed:
                parts.append("sync hooks removed")
            if driver_removed:
                parts.append("merge driver removed")
            if parts:
                print(f"env repo {env_dir}: {', '.join(parts)}", file=out)
    return left


# --- the command ------------------------------------------------------------------


def _user_connectors(user: Scope) -> tuple[Path, dict | None]:
    path = user.root / CONFIG_NAME / "connectors.json"
    if not path.is_file():
        return path, None
    try:
        return path, json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise LoomeError(f"{path}: invalid JSON ({exc})") from None


def _person_inputs(source: Path, user: Scope, env: str, layer: Path | None, person: Path | None,
                   *, automatic: bool = False) -> tuple[dict, dict | None, dict]:
    """Validate a person layer consistently before either kind of restore writes anything."""
    if layer is not None:
        # The checks install would make on the landed skills, made before anything is copied.
        pointers.user_skills(user, pointers.skills_in(source), base=layer / "skills")
        check_extension_names(source, user, layer)
    if person is not None:
        changed = landed_changes(user, person, automatic=automatic)
        if changed:
            raise LoomeError(f"{user.root / USER_NAME} was changed after the last restore ("
                             + ", ".join(changed[:10]) + (" …" if len(changed) > 10 else "")
                             + "); copy those changes into the env repo (or `loome ext add`), "
                             "then restore again")
    prof = environment(source, env, layer)
    person_servers = (mcp_config.load_file(layer / "connectors.json", "person layer connectors.json")
                      if layer is not None else None)
    if person_servers:
        # Connectors the user turned off with `loome ext disable`.
        off = {n for n, e in extensions.collect(layer, user.root).items()
               if e["kind"] == "connector" and not e["enabled"]}
        person_servers = {n: d for n, d in person_servers.items() if n not in off}
    override = retention_override(source, user, prof)
    ext_prof = prof.get("extensions", {})
    if not isinstance(ext_prof, dict) or ext_prof.get("person", True) not in PERSON_MODES \
            or not isinstance(ext_prof.get("person", True), (bool, str)):
        raise LoomeError(f"environment {env}: 'extensions' must be "
                         "{\"person\": true|false|\"owner\"}")

    return prof, person_servers, override


def apply_person(user: Scope, env: str, person: Path) -> tuple[int, list[str], list[str]]:
    """Land `person` into `~/.loome/user/` and refresh user-level host pointers from the
    installed copy without upgrading loome's own files or touching clones.

    Returns `(exit_code, conflicts_or_errors, missing_secrets)`. Atomic with respect to
    conflicts: if validation fails or any host pointer conflicts, `~/.loome/user/`, metadata,
    `config/connectors.json`, and every host file are left unchanged.
    """
    if not user.ledger.is_file():
        return EXIT_ERROR, [f"no install ledger at {user.ledger}"], []
    code_root = user.root
    landed = user.root / USER_NAME
    try:
        person = person.resolve()
        check_person(person)
        copy_person = person
        if landed.resolve() == person:
            copy_person = None
        elif landed.resolve() in person.parents:
            raise LoomeError(f"--person {person} is inside {landed}, which restore replaces")
        prof, person_servers, _ = _person_inputs(code_root, user, env, person, copy_person,
                                                 automatic=True)
        conn_path, conn_data = _user_connectors(user)
        if (person_servers is not None and conn_data is not None
                and conn_data.get("generated_by") != GENERATED):
            return EXIT_BLOCKED, [
                f"{conn_path} was not written by restore; move its servers to the "
                "person layer's connectors.json, then delete it"
            ], []
    except LoomeError as exc:
        return EXIT_ERROR, [str(exc)], []

    meta_files = [
        user.root / LOCAL_NAME / LANDED,
        user.root / LOCAL_NAME / extensions.ENVIRONMENT_FILE,
        user.root / LOCAL_NAME / OWNER_RUN,
        conn_path,
        user.local / installer.SKIPPED_RECORD,
        *(user.root / name for name in (pointers.PERMISSION_RECORD, pointers.POSTURE_RECORD,
                                        pointers.PARALLELISM_RECORD)),
    ]
    with tempfile.TemporaryDirectory(prefix="loome-person-snap-") as snap_dir:
        snap_user = Path(snap_dir) / "user"
        had_landed = landed.exists()
        if had_landed:
            shutil.copytree(landed, snap_user, symlinks=True)
        backups: dict[Path, Path | None] = {}

        def remember(path: Path) -> None:
            if path not in backups:
                copy = Path(snap_dir) / str(len(backups))
                if path.is_symlink() or path.is_file():
                    shutil.copy2(path, copy, follow_symlinks=False)
                    backups[path] = copy
                else:
                    backups[path] = None

        for path in meta_files:
            remember(path)

        def rollback() -> None:
            if landed.exists():
                shutil.rmtree(landed)
            if had_landed and snap_user.exists():
                shutil.copytree(snap_user, landed, symlinks=True)
            for path, saved in backups.items():
                if saved is None:
                    path.unlink(missing_ok=True)
                elif saved.is_symlink() or path.is_symlink():
                    path.unlink(missing_ok=True)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(saved, path, follow_symlinks=False)
                elif not path.is_file() or path.read_bytes() != saved.read_bytes():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(saved, path)

        try:
            if copy_person is not None:
                if landed.exists():
                    shutil.rmtree(landed)
                shutil.copytree(copy_person, landed, ignore=_ignore_person_top_level(copy_person))
            _record(user, env, prof, copy_person, central=None)
            servers = _filter(person_servers, prof, "person") if person_servers is not None else {}
            if person_servers is not None:
                conn_path.parent.mkdir(parents=True, exist_ok=True)
                conn_path.write_bytes(dump_json({"generated_by": GENERATED, "servers": servers}))
            p = installer.plan_pointers(code_root, user)
            if p.conflicts:
                rollback()
                return EXIT_BLOCKED, list(p.conflicts), []
            for rec in p.ptr_remove + p.ptr_write:
                if rec["kind"] == "symlink":
                    remember(user.host / rec["path"])
                elif "file" in rec:
                    remember(user.host / rec["file"])
            installer.apply_pointers(user, p)
        except (LoomeError, OSError) as exc:
            rollback()
            return EXIT_ERROR, [str(exc)], []
        except Exception:
            rollback()
            raise

    needed = sorted({n for d in servers.values() for n in mcp_config.secret_names(d)})
    missing = []
    if needed:
        try:
            st = secrets.status(user.root, needed, commands=False)
            missing = [n for n in needed if st.get(n) != "set"]
        except secrets.SecretError:
            missing = needed
    return (EXIT_MISSING if missing else EXIT_OK), [], missing


def run(source: Path, env: str, person: Path | None, clones: list[Path],
        stubs: Path | None, out, skip_conflicts: bool = False, central: Path | None = None) -> int:
    user = user_scope()
    landed = user.root / USER_NAME

    # 1. Check every input before writing anything.
    if person is not None:
        person = person.resolve()
        check_person(person)
        if landed.resolve() == person:
            person = None  # already in place
        elif landed.resolve() in person.parents:
            raise LoomeError(f"--person {person} is inside {landed}, which restore replaces")
    if central is not None:
        central = sync.check_central(user, central, [p for p in [person, *clones] if p is not None])
    layer = person if person is not None else (landed if landed.is_dir() else None)
    prof, person_servers, override = _person_inputs(source, user, env, layer, person)
    if stubs is not None:
        stubs = stubs.resolve()
        if not stubs.is_dir():
            raise LoomeError(f"--stub-connectors {stubs}: not a directory")
    targets = []
    for clone in clones:
        root = repo_root(clone)
        if clone.resolve() != root:
            raise LoomeError(f"--repo must be the repository root ({root})")
        has_install = (root / LOOME_DIRNAME / LEDGER_NAME).is_file()
        if has_install and stubs is not None:
            raise LoomeError(f"{root}: has its own repo install, whose connectors are "
                             "committed; --stub-connectors cannot replace them")
        # A business repo with no project config of its own takes the project whose registry
        # lists it (`loome repos sync`'s map): its connectors and permission rules.
        found = projectcfg.project_config(root, user.root)
        cfg_root = found.project_root if found else root
        cfg_dir = found.config_dir if found else root / LOOME_DIRNAME / CONFIG_NAME
        where = ".loome/config"
        if found is not None:
            try:  # the config's place relative to its checkout; the central worktree is elsewhere
                where = found.config_dir.relative_to(cfg_root).as_posix()
            except ValueError:
                where = f".loome/projects/{found.slug}/config (central)"
        project = mcp_config.load_file(cfg_dir / "connectors.json",
                                       f"{cfg_root.name}/{where}/connectors.json")
        retention.project_modes(root, override)  # validates the project's and overriding layers' settings
        # The project's permission rules (validated now, rendered clone-locally below).
        policy = permissions.config_policy(Scope("repo", cfg_root, cfg_root / LOOME_DIRNAME), cfg_dir)
        targets.append((root, has_install, project, policy, cfg_root != root))
    if stubs is not None and person_servers is None:
        person_servers = {}  # the stubs are rendered at user level
    conn_path, conn_data = _user_connectors(user)
    if (person_servers is not None and conn_data is not None
            and conn_data.get("generated_by") != GENERATED):
        raise LoomeError(f"{conn_path} was not written by restore; move its servers to the "
                         "person layer's connectors.json, then delete it")
    log = resolve_state_root(user)[0] / STUB_LOG
    print(f"loome restore: environment {env}, {user.label()}", file=out)
    # 2. Person layer.
    if person is not None:
        if landed.exists():
            shutil.rmtree(landed)
        shutil.copytree(person, landed, ignore=_ignore_person_top_level(person))
        print(f"person layer: {person} -> {landed}", file=out)
    elif layer is None:
        print("person layer: none", file=out)
    _record(user, env, prof, person, central)
    if central is not None:
        print(f"central repo: {central}", file=out)

    # 3. User level.
    rendered = {}
    if person_servers is not None:
        servers = _filter(person_servers, prof, "person")
        if stubs is not None:
            servers = stub_servers(servers, stubs, user.root, log, add_fixtures=True)
        rendered["user"] = servers
        conn_path.parent.mkdir(parents=True, exist_ok=True)
        conn_path.write_bytes(dump_json({"generated_by": GENERATED, "servers": servers}))
    code = installer.run(source, user, skip_conflicts=skip_conflicts, dry_run=False,
                         uninstall=False, out=out)
    if code not in (installer.EXIT_OK, installer.EXIT_PARTIAL):
        print("loome restore: the user install was blocked; clones not restored (resolve the "
              "conflicts above, or rerun with --skip-conflicts to leave them in place)", file=out)
        return EXIT_BLOCKED if code == installer.EXIT_BLOCKED else EXIT_ERROR
    # With --skip-conflicts the skipped items are reported (as conflicts above) and are not a failure.
    blocked = code == installer.EXIT_PARTIAL and not skip_conflicts

    # 4. Clones.
    by_name = _filter(person_servers or {}, prof, "person")
    for root, has_install, project, policy, borrowed in targets:
        rules = 0
        skipped_tracked: list[str] = []
        if has_install:
            code = installer.run(source, Scope("repo", root, root / LOOME_DIRNAME),
                                 skip_conflicts=skip_conflicts, dry_run=False, uninstall=False, out=out)
            blocked |= code != installer.EXIT_OK and not (
                skip_conflicts and code == installer.EXIT_PARTIAL)
            names = sorted(project)
        else:
            servers = {n: by_name.get(n, d) for n, d in project.items()}
            servers = _filter(servers, prof, "project")
            if stubs is not None:
                servers = stub_servers(servers, stubs, user.root, log, add_fixtures=False)
            # Tool allows only for connectors the project itself defines here: a person
            # connector of the same name (with the person's secrets) gets none.
            own = {n: d for n, d in servers.items() if n not in by_name}
            policy, skipped = clone_policy(policy, own)
            for rule in skipped:
                print(f"NOTE    {root}: project allow rule {rule!r} not applied (only ask/deny "
                      "rules and the project's own connector tools are; allow it in your "
                      "environment or person layer if you want it)", file=out)
            conflicts, names, rules = project_clone(
                source, user, root, servers, policy,
                skip_tracked=skip_conflicts, skipped_out=skipped_tracked)
            for c in conflicts:
                print(f"CONFLICT {c}", file=out)
            if conflicts:
                if skip_conflicts:
                    print(f"NOTE    {root}: left as it was (conflicts above); nothing in this "
                          "clone was changed", file=out)
                else:
                    blocked = True
                continue
            for f in skipped_tracked:
                detail = "projected remaining hosts" if (names or rules) else "no remaining hosts to project"
                print(f"NOTE    {root}: skipped tracked file {f}; {detail}", file=out)
            if names:
                rendered[str(root)] = servers
        # Trust only clones loome rendered connectors for: trusting also lets the host run
        # whatever the clone's own committed host settings declare. (Rules alone don't:
        # ask/deny rules of an untrusted clone simply wait for the user's trust.)
        if borrowed and names:
            # A business repo that takes a project's config: trusting it would also let the
            # hosts run what that repo commits (hooks, servers) unasked, which the user has
            # not agreed to. They accept each host's trust dialog themselves.
            print(f"NOTE    {root}: not trusted by loome (its connectors come from a project); "
                  "open it once in each host and accept the trust dialog", file=out)
        for note in trust_clone(source, user, root, names) if names and not borrowed else []:
            print(f"NOTE    {note}", file=out)
        modes = retention.project_modes(root, override)
        if not has_install:
            _remember(user, root)
        excluded_host_files = set(skipped_tracked) | (retention.tracked(root) if skip_conflicts else set())
        res = retention.apply(root, modes, retention.filter_command(user.root),
                              retention.doctor_command(user.root),
                              host_files=[f for f in clone_host_files(source, user, root)
                                          if f not in excluded_host_files])
        for note in res["notes"]:
            print(f"NOTE    {root}: {note}", file=out)
        if not borrowed and not has_install and sync.is_project_repo(root):
            # The project repo's own commits and pushes sync the config repos (loome sync).
            for note in sync.install_hooks(root):
                print(f"NOTE    {note}", file=out)
        print(f"clone {root}: connectors {', '.join(names) or 'none'}; permission rules {rules}; "
              f"retention strip {len(res['strip'])}, ignore {len(res['ignore'])}", file=out)

    # 5. Secrets: names only.
    needed = sorted({n for servers in rendered.values() for d in servers.values()
                     for n in mcp_config.secret_names(d)})
    missing = []
    if needed:
        try:
            lookup = secrets.resolver_chain(user.root)
            missing = [n for n in needed if lookup(n) is None]
        except secrets.SecretError as exc:
            print(f"PROBLEM {exc}", file=out)
            missing = needed
    for n in missing:
        print(f"MISSING secret {n} (add it to ~/.loome/secrets.env or a configured store)",
              file=out)
    if stubs is not None:
        print(f"stub calls are recorded in {log}", file=out)
    if blocked:
        print("loome restore: blocked items listed above; the rest is done", file=out)
        return EXIT_BLOCKED
    if missing:
        return EXIT_MISSING
    print("loome restore: ok", file=out)
    return EXIT_OK
