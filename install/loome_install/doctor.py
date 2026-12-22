"""doctor: check one install (files against the ledger, host pointers, ignore rules)."""

from __future__ import annotations

import json
import os
from pathlib import Path

from . import ledger as ledger_mod
from . import extensions, installer, mcp_config, pointers, projectcfg, repos, secrets
from .common import (
    CONFIG_NAME,
    INSTALLED_GROUPS,
    LEDGER_NAME,
    CODEX_BENCH_NAME,
    LOCAL_NAME,
    USER_NAME,
    LoomeError,
    Scope,
    is_excluded,
    is_ignored,
    resolve_state_root,
    safe_git,
    sha256_file,
    user_scope,
)

EXIT_OK = 0
EXIT_PROBLEMS = 1
EXIT_ERROR = 2


def _repo_adapters_match(repo_root: Path, trusted_root: Path) -> bool:
    """True when every pointer spec and adapter module in a repo install is a regular file
    inside repo_root whose bytes match trusted_root (no extra or modified adapter code)."""
    repo_res = repo_root.resolve()
    for group in INSTALLED_GROUPS:
        base = repo_root / group
        if not base.is_dir():
            continue
        if base.is_symlink():
            return False
        for path in base.rglob("*"):
            if path.is_symlink() and path.is_dir():
                return False
            rel = path.relative_to(repo_root)
            if is_excluded(rel):
                continue
            is_spec = path.name == "pointers.json"
            is_adapter_py = group == "adapters" and path.suffix == ".py"
            if not (is_spec or is_adapter_py):
                continue
            if path.is_symlink() or not path.is_file():
                return False
            if not path.resolve().is_relative_to(repo_res):
                return False
            other = trusted_root / rel
            if not other.is_file() or other.is_symlink():
                return False
            try:
                if path.read_bytes() != other.read_bytes():
                    return False
            except OSError:
                return False
    return True


def diagnose(scope: Scope, trusted_root: Path | None = None) -> tuple[list[str], list[str]]:
    """Return (problems, warnings). Raises LoomeError when it cannot check.

    When checking a repo install from another launcher (trusted_root != scope.root),
    never import or execute adapter modules from the repo install itself.
    """
    led = ledger_mod.load(scope)
    if led is None:
        raise LoomeError(f"no install ledger at {scope.ledger}; run loome install first")
    problems: list[str] = []
    warnings: list[str] = []
    root = scope.root

    for rel, entry in sorted(led["files"].items()):
        path = root / rel
        if entry.get("owner") == "user":
            if not path.exists():
                warnings.append(f"user-owned file missing: {rel} (install recreates it)")
            continue
        if not path.is_file() or path.is_symlink():
            problems.append(f"missing: {rel}")
        elif sha256_file(path) != entry["sha256"]:
            problems.append(f"modified: {rel}")

    # codex-bench/ is machine-local bench state (the bench tool's Codex login, logs and scratch
    # files); like the secret store it never enters the ledger or a sync.
    skip = {root / LOCAL_NAME, root / CONFIG_NAME, root / USER_NAME, root / CODEX_BENCH_NAME}
    for path in sorted(root.rglob("*")):
        if any(d == path or d in path.parents for d in skip):
            continue
        rel = path.relative_to(root).as_posix()
        # secrets.env is the machine layer's default secret store (secrets.py), kept on uninstall.
        # permission-rules.json, posture-values.json and parallelism-values.json record loome's
        # own host permission rules, posture values and parallelism values (pointers.py).
        if path.is_dir() or rel in (LEDGER_NAME, "secrets.env", "permission-rules.json",
                                    "posture-values.json", "parallelism-values.json") \
                or is_excluded(Path(rel)):
            continue
        if rel not in led["files"]:
            problems.append(f"unmanaged: {rel}")

    # Never import adapter code from a repo install other than the running launcher.
    foreign_repo = (scope.kind == "repo" and trusted_root is not None
                    and root.resolve() != trusted_root.resolve())
    code_root = trusted_root if foreign_repo else root
    can_run_adapters = (not foreign_repo) or _repo_adapters_match(root, trusted_root)

    if can_run_adapters:
        # Pointers are recomputed from the trusted tree, then compared with disk.
        found = pointers.discover(scope, [code_root])
        want = pointers.desired(code_root, scope, found)
        found_keys = {pointers.key(r) for r in found}
        want_keys = {pointers.key(r) for r in want}
        skipped = installer.skipped_pointers(scope)
        for rec in want:
            if pointers.key(rec) not in found_keys:
                why = pointers.blocker(scope, rec, set())
                if why and pointers.key(rec) in skipped:
                    # The user asked (install --skip-conflicts) to leave their own entry in place.
                    warnings.append(f"pointer skipped, your entry is left in place: "
                                    f"{pointers.describe(rec)} ({why})")
                    continue
                problems.append(f"pointer missing: {pointers.describe(rec)}"
                                + (f" ({why})" if why else ""))
        for rec in found:
            if pointers.key(rec) not in want_keys:
                problems.append(f"pointer stale: {pointers.describe(rec)}")
            else:
                issue = pointers.problem(scope, rec)
                if issue:
                    problems.append(f"pointer broken: {issue}")

        # Host-specific advice (e.g. hooks a host will not run until trusted).
        pattern = pointers.command_pattern(scope, code_root)
        for _pkg, mod in pointers.adapter_modules(code_root, scope):
            if hasattr(mod, "doctor_warnings"):
                warnings.extend(mod.doctor_warnings(
                    pointers.adapter_context(scope),
                    lambda item: any(pattern.search(c) for c in pointers.commands_in(item))))

        if scope.kind == "user":
            trig_problems, trig_warnings, _trig_info = pointers.doctor_triggers(code_root, scope)
            problems.extend(trig_problems)
            warnings.extend(trig_warnings)
    else:
        warnings.append(
            f"repo install at {root} has adapter code or pointer specs differing from this "
            "launcher; skipped pointer and adapter checks for safety (review the repo before "
            f"running `python3 {root}/install/loome.py doctor`)"
        )

    # The user's own extensions: clashes, missing content or externals, project denies.
    if can_run_adapters:
        ids = [sp.get("id") for sp in pointers.load_specs(code_root, scope) if sp.get("kind") == "hook"]
        ext_problems, ext_warnings = extensions.check(
            scope, pointers.skills_in(code_root), ids, extensions.git_toplevel(Path.cwd()))
        problems.extend(ext_problems)
        warnings.extend(ext_warnings)

    if scope.kind == "repo":
        if not is_ignored(scope.host, pointers.LOCAL_PROBE):
            problems.append(".loome/local/ is not git-ignored")
        state, origin = resolve_state_root(scope)
        try:
            rel_state = state.resolve().relative_to(scope.host).as_posix()
        except ValueError:
            rel_state = None
        if rel_state is not None and not is_ignored(scope.host, f"{rel_state}/.probe"):
            problems.append(f"state root {rel_state}/ ({origin}) is inside the repo "
                            "but not git-ignored")
        if user_scope().ledger.is_file():
            warnings.append("a user-level install also exists; inside this repo the repo "
                            "install is in use (records go to its local/)")
    if scope.kind == "user":
        problems.extend(repos.problems(root))
        warnings.extend(secret_warnings(scope))
        from . import sync  # noqa: PLC0415 - sync imports migrate, which doctor needs only here
        warnings.extend(sync.unsynced(scope))
        warnings.extend(sync.drift(root, scope))
        warnings.extend(sync.hook_problems(scope))
        warnings.extend(sync.legacy_records(scope))
        warnings.extend(sync.legacy_config(scope, extensions.git_toplevel(Path.cwd())))
        warnings.extend(sync.central_missing(scope))
        warnings.extend(sync.central_coverage(scope))
        warnings.extend(sync.config_schedules(scope))
    problems.extend(machine_data_shared(scope))
    warnings.extend(machine_only_data(scope))
    warnings.extend(old_lease_warnings(scope))
    pipe_problems, pipe_warnings = pipeline_checks(scope)
    problems.extend(pipe_problems)
    warnings.extend(pipe_warnings)
    return problems, warnings


# Machine-only data (docs/decisions.md 2026-11-28: doctor flags it as not recoverable; since
# 2026-11-30 the store's records are synced into the config repos, and sync.unsynced() names
# what is not there yet).
_MACHINE_ONLY = ("secrets.env", ".db", ".db-wal", ".db-shm", ".sqlite")
_UNTRACK = " (untrack it with `git rm --cached <path>`, then ignore it)"


def _tracked(repo: Path, prefix: str = "") -> list[str]:
    try:
        # No fsmonitor/hooks/diff drivers: a repo's own config must not make doctor run its command.
        proc = safe_git(repo, "ls-files", "-z", "--", prefix or ".", check=False)
    except OSError:  # no git on this machine: nothing to report
        return []
    return [f for f in proc.stdout.split("\0") if f] if proc.returncode == 0 else []


def _listed(hits: list[str]) -> str:
    return ", ".join(hits[:5]) + (" …" if len(hits) > 5 else "")


def machine_data_shared(scope: Scope) -> list[str]:
    """Machine-only files git tracks where they would be committed or synced: a repo
    install's local/, or the env repo the person layer comes from."""
    if scope.kind == "repo":
        rel = scope.root.relative_to(scope.host).as_posix()
        hits = _tracked(scope.host, f"{rel}/{LOCAL_NAME}/")
        return ([f"machine-only data is tracked by git and would be committed: {_listed(hits)}"
                 + _UNTRACK] if hits else [])
    person = extensions.environment(scope.root).get("person_dir")
    if not person or not (Path(person) / ".git").exists():
        return []
    hits = [f for f in _tracked(Path(person))
            if f.endswith(_MACHINE_ONLY) or f.split("/", 1)[0] in (LOCAL_NAME, CODEX_BENCH_NAME, "data", "capture", "feedback")]
    return ([f"the env repo {person} tracks machine-only data, which syncing would copy to "
             f"other machines: {_listed(hits)}" + _UNTRACK] if hits else [])


def old_lease_warnings(scope: Scope) -> list[str]:
    """A project's own lease tool left behind: live leases in its old store, or a non-stub lease.py."""
    from datetime import datetime, timedelta  # noqa: PLC0415
    if scope.kind == "repo":
        projects = [scope.host]
    else:
        from . import sync  # noqa: PLC0415
        projects = sync.project_repos(scope)
    out: list[str] = []
    for proj in projects:
        for f in sorted((proj / "local" / "runtime" / "leases").glob("*.json")):
            try:
                ls = json.loads(f.read_text(encoding="utf-8"))
                live = datetime.fromisoformat(ls["renewed_at"]) + timedelta(minutes=ls["ttl_min"]) > \
                    datetime.now().astimezone()
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if live:
                out.append(f"old lease store {f.parent} still holds a live lease ({f.stem}); "
                           f"copy it with `delivery.py lease migrate --from {f.parent}`")
        for tool in sorted((proj / "modules").glob("**/parallel/lease.py")):
            try:
                stub = "delivery.py" in tool.read_text(encoding="utf-8") and tool.stat().st_size < 2000
            except OSError:
                continue
            if not stub:
                out.append(f"{tool} is a project copy of the lease tool; replace its callers with "
                           "`delivery.py lease` and reduce it to a stub")
    return out


def machine_only_data(scope: Scope) -> list[str]:
    """The project data store when nothing else holds a copy of it (with config repos to sync
    into, sync.unsynced() names what they miss instead)."""
    if scope.kind == "user":
        from . import sync  # noqa: PLC0415
        if sync.env_repo(scope) or sync.project_repos(scope) or sync.central_repo(scope):
            return []
    state, _origin = resolve_state_root(scope)
    override = os.environ.get("LOOME_DATA_DB")  # the store's own override (core/store)
    db = Path(override).expanduser() if override else state / "data" / "loome.db"
    if not db.is_file() or db.stat().st_size == 0 or db.suffix == ".jsonl":
        return []
    # Writes may still sit in the write-ahead log next to the database.
    changed = max(p.stat().st_mtime for p in (db, db.with_name(db.name + "-wal"))
                  if p.is_file())
    if any(e.stat().st_mtime >= changed for e in db.parent.glob("*.jsonl")):
        return []  # an export at least as new: the user decides where it is kept
    return [f"the project data store {db} exists only on this machine and cannot be recovered "
            f"if it is lost; export it with `python3 -B {scope.ref}/core/delivery-workflow/"
            f"delivery.py data export --include-private --out {db.parent}/loome.jsonl` and keep "
            "a copy where it is backed up"]


def needed_secret_names(scope: Scope) -> list[str]:
    """The secret names the connectors restore rendered need: the user level's, and each
    restored clone's project connectors (a business repo's come from its project)."""
    import json  # noqa: PLC0415
    files = [scope.root / CONFIG_NAME / "connectors.json"]
    try:
        clones = json.loads((scope.root / LOCAL_NAME / "restored-clones.json").read_text())["clones"]
    except (OSError, ValueError, KeyError, TypeError):
        clones = []
    for clone in clones:
        root = Path(clone)
        found = projectcfg.project_config(root, scope.root)
        files.append((found.config_dir if found else root / ".loome" / CONFIG_NAME) / "connectors.json")
    names = set()
    for f in files:
        try:
            servers = mcp_config.load_file(f, str(f))
        except LoomeError:
            continue  # restore and install report a broken connectors file themselves
        for decl in servers.values():
            names |= set(mcp_config.secret_names(decl))
    return sorted(names)


def secret_warnings(scope: Scope) -> list[str]:
    """Missing or empty secrets, by name only. Command resolvers are not run here (a password
    manager may ask the user); `loome secret check` runs them."""
    names = needed_secret_names(scope)
    if not names:
        return []
    try:
        found = secrets.status(scope.root, names, commands=False)
    except secrets.SecretError as exc:
        return [str(exc)]
    missing = [n for n, st in found.items() if st == "missing"]
    empty = [n for n, st in found.items() if st == "empty"]
    out = []
    how = f"set each with `python3 {scope.ref}/install/loome.py secret set NAME` (the user types it)"
    if missing:
        where = (" in the dotenv file or the environment; a command resolver may still have them "
                 f"(`python3 {scope.ref}/install/loome.py secret check` asks it)"
                 if secrets.has_command_resolver(scope.root) else "")
        out.append(f"secrets missing{where}: {', '.join(missing)}; {how}")
    if empty:
        out.append(f"secrets set but empty: {', '.join(empty)}; {how}")
    return out


# --- automatic feedback chain: pipeline config & host live/degraded status ---

def _load_pipeline_module():
    """Load core/delivery-workflow/pipeline.py from this running loome install."""
    import importlib.util  # noqa: PLC0415
    path = Path(__file__).resolve().parents[2] / "core" / "delivery-workflow" / "pipeline.py"
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("loome_delivery_pipeline", path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _project_configs(scope: Scope) -> list[Path]:
    """Candidate project.json files relevant to this scope (deduplicated)."""
    import json  # noqa: PLC0415
    rel = Path(".loome") / CONFIG_NAME / "project.json"

    def of(path: Path) -> Path:
        found = projectcfg.project_config(path, scope.root)
        return (found.config_dir / "project.json") if found else path / rel

    candidates: list[Path] = []
    if scope.kind == "repo":
        candidates.append(scope.host / rel)
    else:
        top = extensions.git_toplevel(Path.cwd())
        if top is not None:
            candidates.append(of(top))
        try:
            clones = json.loads((scope.root / LOCAL_NAME / "restored-clones.json").read_text(encoding="utf-8"))["clones"]
        except (OSError, ValueError, KeyError, TypeError):
            clones = []
        for clone in clones:
            candidates.append(of(Path(clone)))
    seen: set[Path] = set()
    out: list[Path] = []
    for path in candidates:
        if path.is_file():
            rp = path.resolve()
            if rp not in seen:
                seen.add(rp)
                out.append(path)
    return out


def pipeline_checks(scope: Scope) -> tuple[list[str], list[str]]:
    """Validate delivery.pipeline in project config(s) and the person layer."""
    import json  # noqa: PLC0415
    pipe_mod = _load_pipeline_module()
    if pipe_mod is None:
        return [], []
    problems: list[str] = []
    warnings: list[str] = []
    person_pipe, env_name, person_src, load_errors = pipe_mod.load_person_layer(user_scope().root)
    for err in load_errors:
        problems.append(f"pipeline: {err}")

    # Validate project-independent person-layer errors once (never dropped or duplicated).
    person_label = person_src or "person layer"
    standalone_person_errors = pipe_mod.validate_person(person_pipe, env_name=env_name)
    seen_person = set(standalone_person_errors)
    for err in standalone_person_errors:
        problems.append(f"pipeline ({person_label}): {err}")

    for cfg_path in _project_configs(scope):
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"pipeline ({cfg_path}): invalid JSON ({exc})")
            continue
        if not isinstance(data, dict):
            problems.append(f"pipeline ({cfg_path}): project config must be an object")
            continue
        delivery = data.get("delivery")
        if delivery is None:
            delivery = {}
        elif not isinstance(delivery, dict):
            problems.append(f"pipeline ({cfg_path}): delivery must be an object")
            continue
        res = pipe_mod.resolve(delivery.get("pipeline"), person_pipe, env_name=env_name)
        for err in res["errors"]:
            if err in seen_person:
                continue
            problems.append(f"pipeline ({cfg_path}): {err}")
        for w in res["warnings"]:
            warnings.append(f"pipeline ({cfg_path}): {w}")
    return problems, warnings


def last_reconcile(scope: Scope) -> str:
    """ISO timestamp of the last feedback reconcile run, or 'never'.

    Checks <state-root>/feedback/last-reconcile.json first (matching data/ and
    requirements/ under <state-root>), with <state-root>/local/feedback/ as fallback.
    """
    import json  # noqa: PLC0415
    state, _ = resolve_state_root(scope)
    marker = state / "feedback" / "last-reconcile.json"
    if not marker.is_file():
        alt = state / "local" / "feedback" / "last-reconcile.json"
        marker = alt if alt.is_file() else marker
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("at"), str) and data["at"].strip():
            return data["at"].strip()
    except (OSError, ValueError):
        pass
    return "never"


def chain_info(scope: Scope, trusted_root: Path | None = None) -> list[str]:
    """Per-host live/degraded status for the feedback chain, plus last reconcile time (§10).

    Never imports adapter code from a foreign repo install whose adapter/pointer files
    differ from `trusted_root` (mirrors `diagnose()`).
    """
    led = ledger_mod.load(scope)
    if led is None:
        return []
    root = scope.root
    foreign_repo = (scope.kind == "repo" and trusted_root is not None
                    and root.resolve() != trusted_root.resolve())
    if foreign_repo and not _repo_adapters_match(root, trusted_root):
        return []
    code_root = trusted_root if foreign_repo else root
    specs = pointers.load_specs(code_root, scope)
    hook_hosts = [sp for sp in specs if sp.get("kind") == "hook-host"]
    if not hook_hosts:
        return []
    found = pointers.discover(scope, [code_root])
    want = pointers.desired(code_root, scope, found)
    found_map = {pointers.key(r): r for r in found}
    pattern = pointers.command_pattern(scope, code_root)
    is_ours = lambda item: any(pattern.search(c) for c in pointers.commands_in(item))  # noqa: E731
    mods = dict(pointers.adapter_modules(code_root, scope))
    reconciled = last_reconcile(scope)
    lines: list[str] = []
    for sp in sorted(hook_hosts, key=lambda s: s["declared_by"]):
        host = Path(sp["declared_by"]).name
        events = sp.get("events") or {}
        target_file = pointers.host_file(sp, scope)
        hook_path = list(sp.get("path") or [])
        want_hooks = [r for r in want if r.get("kind") == "json-list-item"
                      and not r.get("owned")
                      and r.get("file") == target_file
                      and list(r.get("path") or [])[:len(hook_path)] == hook_path]
        reason = None
        if not ({"pre_tool_use", "post_tool_use"} <= set(events)):
            reason = "hooks not mapped"
        elif not want_hooks or any(pointers.key(r) not in found_map for r in want_hooks):
            reason = "hooks missing"
        elif any(pointers.problem(scope, found_map[pointers.key(r)]) for r in want_hooks):
            reason = "hooks broken"
        else:
            mod = mods.get(sp["declared_by"])
            if mod is not None and hasattr(mod, "hooks_trusted"):
                trusted, why = mod.hooks_trusted(pointers.adapter_context(scope, sp), is_ours)
                if not trusted:
                    reason = why or "hooks not trusted"
        if reason is None:
            lines.append(f"chain ({host}): live (hooks mapped and trusted); last reconcile: {reconciled}")
        else:
            lines.append(f"chain ({host}): degraded ({reason}; reconcile only); last reconcile: {reconciled}")
    return lines


def trigger_info(scope: Scope, trusted_root: Path | None = None) -> list[str]:
    """Info lines describing healthy installed platform triggers for `loome doctor`."""
    if scope.kind != "user":
        return []
    led = ledger_mod.load(scope)
    if led is None:
        return []
    root = scope.root
    foreign_repo = (scope.kind == "repo" and trusted_root is not None
                    and root.resolve() != trusted_root.resolve())
    if foreign_repo and not _repo_adapters_match(root, trusted_root):
        return []
    code_root = trusted_root if foreign_repo else root
    _problems, _warnings, info = pointers.doctor_triggers(code_root, scope)
    return info
