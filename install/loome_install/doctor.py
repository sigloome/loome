"""doctor: check one install (files against the ledger, host pointers, ignore rules)."""

from __future__ import annotations

import errno
import json
import os
import re
import stat
from pathlib import Path

from . import ledger as ledger_mod
from . import extensions, installer, mcp_config, plugins_cli, pointers, projectcfg, repos, secrets
from .common import (
    CONFIG_NAME,
    INSTALLED_GROUPS,
    LEDGER_NAME,
    CODEX_BENCH_NAME,
    LOCAL_NAME,
    USER_NAME,
    LoomeError,
    Scope,
    discover_intake_adapters,
    is_excluded,
    is_ignored,
    is_placeholder_value,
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


def diagnose(
    scope: Scope,
    trusted_root: Path | None = None,
    *,
    trigger_info_out: list[str] | None = None,
) -> tuple[list[str], list[str]]:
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
            trig_problems, trig_warnings, trig_info = pointers.doctor_triggers(code_root, scope)
            problems.extend(trig_problems)
            warnings.extend(trig_warnings)
            if trigger_info_out is not None:
                trigger_info_out.extend(trig_info)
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
    wf_problems, wf_warnings = workflow_checks(scope, code_root=code_root)
    problems.extend(wf_problems)
    warnings.extend(wf_warnings)
    pl_problems, pl_warnings = plugin_checks(scope, code_root=code_root)
    problems.extend(pl_problems)
    warnings.extend(pl_warnings)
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


def _project_config_entries(scope: Scope) -> list[tuple[Path, Path]]:
    """Candidate (project.json path, project root) pairs relevant to this scope (deduplicated)."""
    rel = Path(".loome") / CONFIG_NAME / "project.json"

    def of(path: Path) -> tuple[Path, Path]:
        found = projectcfg.project_config(path, scope.root)
        if found:
            return found.config_dir / "project.json", found.project_root
        return path / rel, path

    candidates: list[tuple[Path, Path]] = []
    if scope.kind == "repo":
        candidates.append((scope.host / rel, scope.host))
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
    out: list[tuple[Path, Path]] = []
    for path, proj_root in candidates:
        if path.is_file():
            rp = path.resolve()
            if rp not in seen:
                seen.add(rp)
                out.append((path, proj_root))
    return out


def _project_configs(scope: Scope) -> list[Path]:
    """Candidate project.json files relevant to this scope (deduplicated)."""
    return [cfg_path for cfg_path, _ in _project_config_entries(scope)]


_INTAKE_CONDITIONS = frozenset({"source", "requester", "assignee", "type", "kind", "space", "project", "repo", "lane", "text_any"})
_INTAKE_PRIORITIES = frozenset({"P0", "P1", "P2", "P3"})
_INTAKE_RULE_ACTIONS = frozenset({"accept", "triage", "block_auto_start"})
_CALLBACK_EVENTS = frozenset({
    "work_item.created", "work_item.needs_info", "work_item.ready", "work_item.in_progress",
    "work_item.verifying", "work_item.declined", "work_item.duplicate", "work_item.cancelled",
    "work_item.done", "work_item.mr_ready", "work_item.test_deployed", "work_item.accepted",
    "work_item.merged", "work_item.released", "work_item.completed",
})
_CALLBACK_KINDS = frozenset({"notify", "loop", "unblock", "archive"})
_CALLBACK_TRUST_ZONES = frozenset({"public_oss", "internal_git", "internal_im"})
_CALLBACK_LOOP_ACTIONS = frozenset({"record_fixed_in", "promote_decisions_preview", "checks_sync_hint"})
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_SAFE_ADAPTER_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def _validate_intake_rule(rule: object, label: str) -> list[str]:
    errors: list[str] = []
    if not isinstance(rule, dict):
        return [f"{label}: rule must be an object"]
    rid = rule.get("id")
    if not isinstance(rid, str) or not rid.strip():
        errors.append(f"{label}: rule needs a non-empty string 'id'")
        rid_lbl = "<unnamed>"
    else:
        rid_lbl = rid.strip()
    when = rule.get("when")
    if not isinstance(when, dict) or not when:
        errors.append(f"{label} rule {rid_lbl!r}: 'when' must be a non-empty object")
    else:
        for key, wanted in when.items():
            if key not in _INTAKE_CONDITIONS:
                errors.append(f"{label} rule {rid_lbl!r}: unknown condition {key!r}")
            elif not (isinstance(wanted, list) and wanted and all(isinstance(w, str) and w for w in wanted)):
                errors.append(f"{label} rule {rid_lbl!r}: condition {key!r} must be a non-empty list of strings")
    then = rule.get("then")
    if then is not None:
        if not isinstance(then, dict):
            errors.append(f"{label} rule {rid_lbl!r}: 'then' must be an object")
        else:
            prio = then.get("priority")
            if prio is not None and (not isinstance(prio, str) or prio not in _INTAKE_PRIORITIES):
                errors.append(f"{label} rule {rid_lbl!r}: invalid priority {prio!r}")
            action = then.get("action")
            if action is not None and (not isinstance(action, str) or action not in _INTAKE_RULE_ACTIONS):
                errors.append(
                    f"{label} rule {rid_lbl!r}: invalid action {action!r} "
                    f"(expected one of {', '.join(sorted(_INTAKE_RULE_ACTIONS))})"
                )
            if "auto_start" in then and not isinstance(then["auto_start"], bool):
                errors.append(f"{label} rule {rid_lbl!r}: 'auto_start' must be true or false")
    return errors


def _resolve_trusted_requesters_path(raw_path: str, rules_dir: Path, ir_path: Path) -> tuple[Path | None, str | None]:
    p = Path(raw_path.strip()).expanduser()
    if p.is_absolute():
        if p.is_symlink():
            return None, f"workflow ({ir_path}): trusted_requesters_file ({p}) must not be a symlink"
        return p, None
    cur = rules_dir
    for part in p.parts:
        if part in ("", "."):
            continue
        cur = cur / part
        if part != ".." and cur.is_symlink():
            return None, f"workflow ({ir_path}): trusted_requesters_file ({cur}) must not be a symlink"
    return cur, None


def _validate_trusted_requesters(ir_data: dict, ir_path: Path) -> list[str]:
    """Validate optional inline and file-backed trusted requester whitelists in intake-rules.json."""
    errors: list[str] = []
    if "trusted_requesters" in ir_data:
        raw_tr = ir_data["trusted_requesters"]
        if not isinstance(raw_tr, list) or not all(isinstance(r, str) and r.strip() for r in raw_tr):
            errors.append(f"workflow ({ir_path}): 'trusted_requesters' must be a list of non-empty strings")
    if "trusted_requesters_file" in ir_data:
        raw_trf = ir_data["trusted_requesters_file"]
        if not isinstance(raw_trf, str) or not raw_trf.strip():
            errors.append(f"workflow ({ir_path}): 'trusted_requesters_file' must be a non-empty string")
            return errors
        trf_path, sym_err = _resolve_trusted_requesters_path(raw_trf, ir_path.parent, ir_path)
        if sym_err is not None or trf_path is None:
            if sym_err:
                errors.append(sym_err)
            return errors
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(trf_path, flags)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                errors.append(f"workflow ({ir_path}): trusted_requesters_file ({trf_path}) must not be a symlink")
            elif exc.errno == errno.ENOENT:
                errors.append(f"workflow ({ir_path}): trusted_requesters_file ({trf_path}) does not exist")
            else:
                errors.append(f"workflow ({ir_path}): cannot read trusted_requesters_file {trf_path} ({exc})")
            return errors
        try:
            st = os.fstat(fd)
        except OSError as exc:
            os.close(fd)
            errors.append(f"workflow ({ir_path}): cannot read trusted_requesters_file {trf_path} ({exc})")
            return errors
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            errors.append(f"workflow ({ir_path}): trusted_requesters_file ({trf_path}) must be a regular file")
            return errors
        try:
            with os.fdopen(fd, "r", encoding="utf-8") as fh:
                loaded_trf = json.loads(fh.read())
        except (OSError, ValueError) as exc:
            errors.append(f"workflow ({ir_path}): invalid trusted_requesters_file {trf_path} ({exc})")
            return errors
        if not isinstance(loaded_trf, dict):
            errors.append(f"workflow ({ir_path}): trusted_requesters_file ({trf_path}) must be a JSON object")
            return errors
        trf_sv = loaded_trf.get("schema_version")
        if type(trf_sv) is not int or trf_sv != 1:
            errors.append(
                f"workflow ({ir_path}): trusted_requesters_file ({trf_path}) "
                f"unsupported schema_version {trf_sv!r} (expected 1)"
            )
        trf_reqs = loaded_trf.get("requesters")
        if (not isinstance(trf_reqs, list)
                or not all(isinstance(r, str) and r.strip() for r in trf_reqs)):
            errors.append(
                f"workflow ({ir_path}): trusted_requesters_file ({trf_path}) "
                "'requesters' must be a list of non-empty strings"
            )
    return errors


def _validate_callback_spec(spec: object, label: str, code_root: Path) -> list[str]:
    if not isinstance(spec, dict):
        return [f"{label}: callback entry must be an object"]
    errors: list[str] = []
    kind = spec.get("kind")
    if not isinstance(kind, str) or kind not in _CALLBACK_KINDS:
        errors.append(f"{label}: callback kind must be one of {', '.join(sorted(_CALLBACK_KINDS))}")
    raw_on = spec.get("on")
    on_list = [raw_on.strip()] if isinstance(raw_on, str) and raw_on.strip() else (
        [e.strip() for e in raw_on if isinstance(e, str) and e.strip()]
        if isinstance(raw_on, list) and raw_on and all(isinstance(e, str) and e.strip() for e in raw_on)
        else None
    )
    if not on_list:
        errors.append(f"{label}: callback 'on' must be a non-empty event name or list")
    else:
        bad = [e for e in on_list if e not in _CALLBACK_EVENTS]
        if bad:
            errors.append(f"{label}: unknown callback event(s): {', '.join(bad)}")
    if kind == "notify":
        tz = spec.get("trust_zone")
        if tz is not None and (not isinstance(tz, str) or tz not in _CALLBACK_TRUST_ZONES):
            errors.append(f"{label}: unknown callback trust_zone {tz!r}")
        mode = spec.get("mode")
        if mode is not None and (not isinstance(mode, str) or mode not in ("draft", "auto")):
            errors.append(f"{label}: callback mode must be one of: draft, auto")
        delivery = spec.get("delivery")
        if delivery is not None and (not isinstance(delivery, str) or delivery not in ("local", "relay")):
            errors.append(f"{label}: callback delivery must be one of: local, relay")
        adapter = spec.get("adapter")
        if adapter is not None:
            if not isinstance(adapter, str) or not _SAFE_ADAPTER_RE.fullmatch(adapter.strip()):
                errors.append(f"{label}: invalid callback adapter {adapter!r}")
            else:
                adapters_dir = code_root / "adapters"
                ad_dir = adapters_dir / adapter.strip()
                if (adapters_dir.is_symlink() or ad_dir.is_symlink()
                        or not _validate_adapter_rel_file(ad_dir, "callback/handler.py")):
                    errors.append(f"{label}: callback adapter {adapter!r} has no valid handler under {ad_dir}")
    elif kind == "loop":
        actions = spec.get("actions")
        if not isinstance(actions, list) or not actions or any(
                not isinstance(a, str) or a not in _CALLBACK_LOOP_ACTIONS for a in actions):
            errors.append(f"{label}: loop callback needs valid 'actions'")
    return errors


def _validate_adapter_rel_file(adapter_dir: Path, rel: str) -> bool:
    p = Path(rel)
    if p.is_absolute():
        return False
    cur = adapter_dir
    for part in p.parts:
        if part in ("", ".", ".."):
            return False
        cur = cur / part
        try:
            if cur.is_symlink():
                return False
        except (OSError, ValueError):
            return False
    try:
        cur.resolve().relative_to(adapter_dir.resolve())
    except (OSError, ValueError):
        return False
    return cur.is_file()


def _rule_covers_default(rules_list: list, default_rule: dict) -> bool:
    want_id = default_rule.get("id")
    want_when = default_rule.get("when") if isinstance(default_rule.get("when"), dict) else {}
    for r in rules_list:
        if not isinstance(r, dict):
            continue
        if want_id and r.get("id") == want_id:
            return True
        rw = r.get("when")
        if not isinstance(rw, dict) or not want_when:
            continue
        if all(
            isinstance(rw.get(k), list) and any(v in rw[k] for v in vals)
            for k, vals in want_when.items()
            if isinstance(vals, list) and vals
        ):
            return True
    return False


def workflow_checks(scope: Scope, code_root: Path | None = None) -> tuple[list[str], list[str]]:
    """Validate intake rules, owner consistency, enabled provider rules, and adapter callback hooks."""
    adapters_root = code_root or scope.root
    problems: list[str] = []
    warnings: list[str] = []

    adapters = discover_intake_adapters(adapters_root)
    for ad in adapters:
        if ad.get("error"):
            problems.append(f"intake adapter ({ad['channel_path']}): {ad['error']}")
            continue
        for idx, drule in enumerate(ad.get("default_rules") or []):
            problems.extend(_validate_intake_rule(drule, f"intake adapter ({ad['channel_path']})[{idx}]"))
        for key in ("callback_hooks", "callback_handler"):
            rel = ad.get(key)
            if rel and not _validate_adapter_rel_file(ad["adapter_dir"], rel):
                problems.append(f"intake adapter ({ad['adapter']}): broken {key} reference {rel!r}")

    for cfg_path, proj_root in _project_config_entries(scope):
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue  # pipeline_checks already flags invalid JSON
        if not isinstance(data, dict):
            continue
        paths = data.get("paths")
        if paths is not None and not isinstance(paths, dict):
            problems.append(f"workflow ({cfg_path}): paths must be an object")
            paths = {}
        elif paths is None:
            paths = {}
        delivery = data.get("delivery")
        if delivery is not None and not isinstance(delivery, dict):
            continue  # pipeline_checks already flags delivery type errors
        if delivery is None:
            delivery = {}

        # delivery.roles.owner
        roles = delivery.get("roles")
        roles_owner: str | None = None
        if roles is not None and not isinstance(roles, dict):
            problems.append(f"workflow ({cfg_path}): delivery.roles must be an object")
        elif isinstance(roles, dict):
            raw_ro = roles.get("owner")
            if raw_ro is not None and not isinstance(raw_ro, str):
                problems.append(f"workflow ({cfg_path}): delivery.roles.owner must be a string")
            elif is_placeholder_value(raw_ro):
                warnings.append(
                    f"workflow ({cfg_path}): delivery.roles.owner is unset; set delivery.roles.owner "
                    "or run `loome init --owner <username>`"
                )
            else:
                roles_owner = raw_ro.strip()
        else:
            warnings.append(
                f"workflow ({cfg_path}): delivery.roles.owner is unset; set delivery.roles.owner "
                "or run `loome init --owner <username>`"
            )

        # delivery.intake_processor
        ip = delivery.get("intake_processor")
        if ip is not None:
            if not isinstance(ip, dict) or set(ip) - {"push"}:
                problems.append(f"workflow ({cfg_path}): delivery.intake_processor must be an object with optional 'push'")
            else:
                push = ip.get("push")
                if push is not None:
                    if not isinstance(push, dict) or set(push) - {"times", "weekdays_only"}:
                        problems.append(f"workflow ({cfg_path}): delivery.intake_processor.push has invalid structure or unknown keys")
                    else:
                        if "times" in push:
                            times = push.get("times")
                            if not (isinstance(times, list) and times
                                    and all(isinstance(t, str) and _HHMM_RE.match(t) for t in times)):
                                problems.append(f"workflow ({cfg_path}): delivery.intake_processor.push.times must be HH:MM strings")
                        if "weekdays_only" in push:
                            wdo = push.get("weekdays_only")
                            if not isinstance(wdo, bool):
                                problems.append(f"workflow ({cfg_path}): delivery.intake_processor.push.weekdays_only must be a boolean")

        # delivery.callbacks
        cb_cfg = delivery.get("callbacks")
        if cb_cfg is not None:
            if not isinstance(cb_cfg, dict):
                problems.append(f"workflow ({cfg_path}): delivery.callbacks must be an object")
            elif "defaults" in cb_cfg:
                defs = cb_cfg.get("defaults")
                if not isinstance(defs, list):
                    problems.append(f"workflow ({cfg_path}): delivery.callbacks.defaults must be a list")
                else:
                    for idx, spec in enumerate(defs):
                        problems.extend(_validate_callback_spec(
                            spec, f"workflow ({cfg_path}) callbacks.defaults[{idx}]", adapters_root,
                        ))

        # paths.intake_rules
        raw_ir = paths.get("intake_rules")
        ir_path: Path | None = None
        ir_data: dict | None = None
        ir_rules: list | None = None
        if raw_ir is not None and not isinstance(raw_ir, str):
            problems.append(f"workflow ({cfg_path}): paths.intake_rules must be a string")
        elif not raw_ir or not raw_ir.strip():
            warnings.append(
                f"workflow ({cfg_path}): paths.intake_rules is not configured; add intake rules "
                "or run `loome init --owner <username>`"
            )
        else:
            p_ir = Path(raw_ir.strip()).expanduser()
            ir_path = p_ir if p_ir.is_absolute() else (proj_root / p_ir)
            if ir_path.is_symlink():
                problems.append(f"workflow ({cfg_path}): paths.intake_rules ({ir_path}) must not be a symlink")
            elif not ir_path.is_file():
                warnings.append(
                    f"workflow ({cfg_path}): intake rules file {ir_path} does not exist; create it "
                    "or run `loome init --owner <username>`"
                )
            else:
                try:
                    loaded_ir = json.loads(ir_path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    problems.append(f"workflow ({ir_path}): invalid JSON ({exc})")
                    loaded_ir = None
                if loaded_ir is not None and not isinstance(loaded_ir, dict):
                    problems.append(f"workflow ({ir_path}): intake rules must be a JSON object")
                elif isinstance(loaded_ir, dict):
                    ir_data = loaded_ir
                    if "schema_version" not in ir_data:
                        warnings.append(
                            f"workflow ({ir_path}): missing schema_version: 1; update intake-rules.json "
                            "or run `loome init --owner <username>`"
                        )
                    else:
                        sv = ir_data.get("schema_version")
                        if type(sv) is not int or sv not in (1, 2):
                            problems.append(
                                f"workflow ({ir_path}): unsupported schema_version {sv!r} (expected 1 or 2)"
                            )
                    if "actor_aliases" in ir_data:
                        aa = ir_data["actor_aliases"]
                        if not isinstance(aa, dict) or not all(
                            isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
                            for k, v in aa.items()
                        ):
                            problems.append(
                                f"workflow ({ir_path}): actor_aliases must be an object of non-empty string pairs"
                            )
                    raw_owner = ir_data.get("owner")
                    ir_owner: str | None = None
                    if raw_owner is not None and not isinstance(raw_owner, str):
                        problems.append(f"workflow ({ir_path}): owner must be a string")
                    elif is_placeholder_value(raw_owner):
                        warnings.append(
                            f"workflow ({ir_path}): intake rules owner is unset; set \"owner\" to your "
                            "username or run `loome init --owner <username>`"
                        )
                    else:
                        ir_owner = raw_owner.strip()
                    if ir_owner and roles_owner and ir_owner != roles_owner:
                        problems.append(
                            f"workflow ({cfg_path}): delivery.roles.owner ({roles_owner!r}) conflicts "
                            f"with intake_rules owner ({ir_owner!r})"
                        )
                    dp = ir_data.get("default_priority")
                    if dp is not None and (not isinstance(dp, str) or dp not in _INTAKE_PRIORITIES):
                        problems.append(f"workflow ({ir_path}): invalid default_priority {dp!r}")
                    problems.extend(_validate_trusted_requesters(ir_data, ir_path))
                    if "rules" not in ir_data:
                        warnings.append(
                            f"workflow ({ir_path}): missing 'rules' list; add default rules "
                            "or run `loome init --owner <username>`"
                        )
                    elif not isinstance(ir_data["rules"], list):
                        problems.append(f"workflow ({ir_path}): 'rules' must be a list")
                    else:
                        ir_rules = ir_data["rules"]
                        for idx, rule in enumerate(ir_rules):
                            problems.extend(_validate_intake_rule(rule, f"workflow ({ir_path})[{idx}]"))

        # delivery.entrypoints.requirements.provider & enabled adapter checks
        eps = delivery.get("entrypoints")
        req_ep = eps.get("requirements") if isinstance(eps, dict) else None
        provider = req_ep.get("provider") if isinstance(req_ep, dict) else None
        if provider is not None and not isinstance(provider, str):
            problems.append(f"workflow ({cfg_path}): delivery.entrypoints.requirements.provider must be a string")
        elif isinstance(provider, str) and provider.strip() and provider.strip() != "local":
            prov = provider.strip()
            adapters_dir = adapters_root / "adapters"
            if not _SAFE_ADAPTER_RE.fullmatch(prov):
                problems.append(f"workflow ({cfg_path}): invalid requirements provider {prov!r}")
            else:
                prov_dir = adapters_dir / prov
                if adapters_dir.is_symlink() or prov_dir.is_symlink():
                    problems.append(
                        f"workflow ({cfg_path}): requirements provider {prov!r} resolves through a symlink"
                    )
                elif not _validate_adapter_rel_file(prov_dir, "requirements/provider.md"):
                    warnings.append(
                        f"workflow ({cfg_path}): requirements provider {prov!r} has no adapter "
                        f"requirements/provider.md under {adapters_dir}"
                    )
                matched = next(
                    (a for a in adapters if not a.get("error")
                     and (a["adapter"] == prov or a.get("requirements_provider") == prov)),
                    None,
                )
                if matched is not None:
                    if not (matched.get("callback_hooks") or matched.get("callback_handler")):
                        warnings.append(
                            f"workflow ({cfg_path}): enabled provider {prov!r} has no callback hooks/handler declared"
                        )
                    if ir_rules is not None:
                        label_ir = str(ir_path or cfg_path)
                        for drule in matched.get("default_rules") or []:
                            if isinstance(drule, dict) and not _rule_covers_default(ir_rules, drule):
                                warnings.append(
                                    f"workflow ({label_ir}): enabled provider {prov!r} is missing rule "
                                    f"{drule.get('id')!r}; add it or run `loome init --owner <username>`"
                                )

    return problems, warnings


def plugin_checks(scope: Scope, code_root: Path | None = None) -> tuple[list[str], list[str]]:
    """Static plugin manifest, config-layer, provider and dependency checks (zero plugin imports)."""
    root = code_root or scope.root
    if not (root / "core" / "workflow" / "plugins.py").is_file():
        return [], []
    proj_configs = _project_configs(scope)
    targets: list[Path | None] = list(proj_configs) if proj_configs else [None]
    problems: list[str] = []
    warnings: list[str] = []
    seen_p: set[str] = set()
    seen_w: set[str] = set()
    for cfg_path in targets:
        try:
            res, extra_problems, extra_warnings = plugins_cli.resolve_for_scope(scope, root, cfg_path)
        except Exception as exc:  # noqa: BLE001 - doctor reports check errors instead of crashing
            msg = f"plugin: cannot check plugins ({exc})"
            if msg not in seen_p:
                seen_p.add(msg)
                problems.append(msg)
            continue
        for prob in list(res.problems) + extra_problems:
            msg = f"plugin: {prob}"
            if msg not in seen_p:
                seen_p.add(msg)
                problems.append(msg)
        for warn in list(res.warnings) + extra_warnings:
            msg = f"plugin: {warn}"
            if msg not in seen_w:
                seen_w.add(msg)
                warnings.append(msg)
    return problems, warnings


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
    del trusted_root
    if scope.kind != "user" or ledger_mod.load(scope) is None:
        return []
    _problems, _warnings, info = pointers.doctor_triggers(scope.root, scope)
    return info
