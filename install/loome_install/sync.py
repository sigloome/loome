"""loome sync: keep this machine's config and records in the config repos, and the repos in step.

    loome.py sync [--repo PROJECT] [--no-push] [--strategy mine|theirs|merge] [--replace] [--yes]
    loome.py sync --hook pre-commit|pre-push --repo PROJECT     (what the git hooks run)

The config repos are the user's env repo (the person layer the last restore landed) and each
project repo restore set up on this machine (a clone with a committed `.loome/config/`; business
repos and repo installs are not config repos). A third repo, the central repo (`central_dir` in
the environment record, set with `restore --central`), holds every project's shared records: the
remote default branch of a project repo, in a linked worktree made by `sync --central-from` (a
standalone repo works the same). A branch guard (pre-commit) refuses record changes in other
checkouts of that repo; `sync --settle-branch` fixes them.
Design: docs/decisions.md "2026-11-30 (config sync: decided by the agent)" and "2026-12-03 (one
central repo for every project's config and shared records)". In order:

 1. Pull (`git pull --rebase`) each config repo that has an upstream, so another machine's
    changes come first. Not in the pre-commit hook (no network while committing).
 2. Capture (the `local` environment only): this machine's host settings go into the env repo
    through `migrate user`'s merge (confmerge, three-way against what this machine wrote last).
    A conflict is settled by --strategy, at a terminal by the user, and in a hook by keeping the
    repo's value (reported, never overwritten).
 3. Records: each repo's export is merged into the local store, then the store's part is
    exported back, sorted and stable (`loome data export --stable`). The user part is
    `records.loome.jsonl` at the env repo root. Each project's part goes to
    `.loome/projects/<slug>/records.loome.jsonl` in the central repo when there is one (a slug is every
    project the store's project part names, plus every such directory already there), else to
    `.loome/records.loome.jsonl` in the project repo. The git merge driver is registered for
    these files, so a pull merges records, not lines. A bot run writes no user part. With a
    central repo, a project repo's own `.loome/records.loome.jsonl` is only read (merged into the
    store, with a NOTE that the central repo supersedes it), never written or staged.
 4. Commit: the env repo gets a `loome sync` commit of loome's files only, and the central repo a
    `loome sync: records +N new ~M updated (...)` commit of its `.loome/projects/*/records.loome.jsonl` only. Without a central
    repo a project repo's records file joins the commit being made (pre-commit hook), or gets
    its own commit; with one, project repos get no loome commit at all.
 5. Push (not in the pre-commit hook, not with --no-push or `"sync": {"push": false}`): each
    repo that has an upstream is pushed there, never forced; no remote is ever added.

`"sync": {"auto": false}` in the user install's config/loome.json turns the hooks off. Restore
writes the hooks (`pre-commit`, `pre-push`) into each project repo's own git hooks directory,
clone-local; a repo whose hooks belong to a hook manager gets a NOTE with the line to add.
"""

from __future__ import annotations

from contextlib import contextmanager
import errno
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

from . import extensions, migrate, projectcfg, retention
from .common import CATCH_UP, CONFIG_NAME, DEFERRED_STATE_NAME, LEDGER_NAME, LOCAL_NAME, \
    LOOME_DIRNAME, USER_NAME, LoomeError, Scope, dump_json, resolve_state_root, \
    sha256_file, write_atomic

USER_RECORDS = "records.loome.jsonl"  # at the env repo root
PROJECT_RECORDS = f"{LOOME_DIRNAME}/records.loome.jsonl"  # in a project repo
CENTRAL_RECORDS_NAME = "records.loome.jsonl"
CENTRAL_DIRNAME = f"{LOOME_DIRNAME}/projects"
CENTRAL_PATTERN = f"{CENTRAL_DIRNAME}/*/{CENTRAL_RECORDS_NAME}"  # one file per project slug
CENTRAL_BRANCH = "loome-central"  # the local branch of a central worktree this module creates
CALLBACKS_DIRNAME = "callbacks"
CALLBACKS_ARCHIVE_REL = f"{CALLBACKS_DIRNAME}/archive.jsonl"
CALLBACKS_RELAY_QUEUE_REL = f"{CALLBACKS_DIRNAME}/relay_queue.jsonl"
CALLBACKS_RELAY_RECEIPTS_REL = f"{CALLBACKS_DIRNAME}/relay_receipts.jsonl"
RELAY_MEDIA_DIRNAME = "relay_media"
RELAY_MEDIA_BRANCH = "loome/relay-media"
RELAY_MEDIA_MAX_BYTES = 1 * 1024 * 1024
RELAY_MEDIA_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
PERSON_CALLBACK_SPECS = (
    (CALLBACKS_ARCHIVE_REL, ("idempotency_key", "archive_id"), ("at", "idempotency_key"), ".archive.lock"),
    (CALLBACKS_RELAY_QUEUE_REL, ("idempotency_key", "relay_id"), ("created_at", "relay_id"), ".relay.lock"),
    (CALLBACKS_RELAY_RECEIPTS_REL, ("receipt_id",), ("at", "receipt_id"), ".relay.lock"),
)
PERSON_CALLBACK_FILES = tuple(spec[0] for spec in PERSON_CALLBACK_SPECS)
EXIT_GUARD = 4  # a pre-commit hook refuses the commit
BOT_CENTRAL_NOTE = ("a bot run leaves the central repo {} alone, so the project records in this "
                    "store are not exported anywhere (the bot has its own state; give it its own "
                    "central worktree to export them)")
# Extension files belong to the specific ext action, never a project hook or a bulk sync.
PERSON_FILES = ("connectors.json", "environments", USER_RECORDS, *PERSON_CALLBACK_FILES)
HOOK_MARK = "# loome sync hook"
ACTIVE = "LOOME_SYNC_ACTIVE"  # set while loome itself commits: the hooks then do nothing
HOOKS = ("pre-commit", "pre-push")
SYNC_LOCK_NAME = "sync.lock"
DEBOUNCE_LOCK_NAME = "sync-debounce.lock"
SYNC_STATE_NAME = "records-sync-state.json"
PENDING_STATE_NAME = "records-sync-pending.json"
DEFAULT_PULL_TTL_SECONDS = 60.0
DEFAULT_PUSH_DEBOUNCE_SECONDS = 3.0
EXIT_OK, EXIT_PROBLEM, EXIT_INPUT, EXIT_NEEDS_USER = 0, 1, 2, 3


def _non_negative_float(value, default: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return default
    return float(value)


def settings(root: Path) -> dict:
    """`sync` in the user install's config/loome.json: auto (the hooks), push, and intake sync."""
    try:
        data = json.loads((root / CONFIG_NAME / "loome.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    cfg = data.get("sync") if isinstance(data, dict) and isinstance(data.get("sync"), dict) else {}
    auto = cfg.get("auto", True) is not False
    return {
        "auto": auto,
        "push": cfg.get("push", True) is not False,
        "intake_auto": auto and (cfg.get("intake_auto", True) is not False),
        "pull_ttl_seconds": _non_negative_float(cfg.get("pull_ttl_seconds"), DEFAULT_PULL_TTL_SECONDS),
        "push_debounce_seconds": _non_negative_float(cfg.get("push_debounce_seconds"), DEFAULT_PUSH_DEBOUNCE_SECONDS),
    }


@contextmanager
def sync_lock(user: Scope):
    """Process-level advisory file lock serializing git sync and store exports on this machine."""
    state_root = resolve_state_root(user)[0]
    lock_path = state_root / SYNC_LOCK_NAME
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if fcntl is None:  # pragma: no cover - non-POSIX fallback
        yield
        return
    with open(lock_path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def read_records_sync_state(user: Scope) -> dict:
    path = resolve_state_root(user)[0] / SYNC_STATE_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_records_sync_state(user: Scope, **updates) -> dict:
    state = read_records_sync_state(user)
    state.update(updates)
    write_atomic(resolve_state_root(user)[0] / SYNC_STATE_NAME, dump_json(state))
    return state


def touch_pending_sync(user: Scope) -> Path:
    path = resolve_state_root(user)[0] / PENDING_STATE_NAME
    write_atomic(path, dump_json({"pending_at": time.time()}))
    return path


def _mark_deferred(user: Scope, hook: str, repo: Path | None, blocked: list[str]) -> None:
    try:
        write_atomic(resolve_state_root(user)[0] / DEFERRED_STATE_NAME, dump_json(
            {"deferred_at": time.time(), "hook": hook, "repo": str(repo) if repo else None,
             "blocked": blocked, "catch_up": CATCH_UP}))
    except OSError:
        pass  # the printed line still names the catch-up


def clear_deferred(user: Scope) -> None:
    path = resolve_state_root(user)[0] / DEFERRED_STATE_NAME
    if path.is_file():
        path.unlink()


def _unwritable(repo: Path) -> str | None:
    """The first place a records sync of REPO must write but may not (EPERM/EACCES/EROFS, as a
    host sandbox gives): the work tree, its git dir (index.lock), the common dir's config (the
    merge driver). None when all can be written or the repo cannot be read (the run reports that)."""
    rev = git(repo, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir")
    lines = rev.stdout.splitlines() if rev.returncode == 0 else []
    if len(lines) < 2:
        return None
    git_dir, common_dir = Path(lines[0]), Path(lines[1])
    for d in (repo, git_dir):
        try:
            fd, tmp = tempfile.mkstemp(prefix=".loome-probe-", dir=d)
            os.close(fd)
            os.unlink(tmp)
        except PermissionError:
            return str(d)
        except OSError as exc:
            if exc.errno == errno.EROFS:
                return str(d)
            if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
                continue
            raise
    config = common_dir / "config"
    try:
        os.close(os.open(config, os.O_WRONLY | os.O_APPEND))
    except PermissionError:
        return str(config)
    except OSError as exc:
        if exc.errno == errno.EROFS:
            return str(config)
        if not isinstance(exc, (FileNotFoundError, NotADirectoryError, IsADirectoryError)):
            raise
    return None


# Repo-local variables set by git hooks / git -C that must not leak into another repo.
_LOCAL_GIT_VARS = frozenset({
    "GIT_DIR",
    "GIT_INDEX_FILE",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_QUARANTINE_PATH",
    "GIT_PREFIX",
    "GIT_IMPLICIT_WORK_TREE",
})


def _clean_env() -> dict:
    """The environment for git in another repo: strip repo-local GIT_* vars only."""
    return {k: v for k, v in os.environ.items() if k not in _LOCAL_GIT_VARS}


def git(repo: Path, *args: str, own: bool = False,
        extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = {**(os.environ if own else _clean_env()), ACTIVE: "1", **(extra_env or {})}
    if sys.executable:
        py_dir = str(Path(sys.executable).parent)
        # Prepend the active Python dir so git credential helpers, hooks, clean filters, and
        # merge drivers resolve python3 to this interpreter rather than macOS /usr/bin/python3 (3.9).
        parts = [p for p in (env.get("PATH") or "").split(os.pathsep) if p]
        if not parts:
            parts = [p for p in os.defpath.split(os.pathsep) if p]
        new_path = os.pathsep.join(parts if parts[0] == py_dir else [py_dir, *(p for p in parts if p != py_dir)])
        if env.get("PATH") != new_path:
            env["PATH"] = new_path
    # quotePath off: a non-ASCII path (a project slug) must come back as itself, not octal-quoted.
    return subprocess.run(["git", "-C", str(repo), "-c", "core.quotePath=false", *args],
                          capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL)


def project_slug(repo: Path) -> str:
    """The project's records slug: delivery.project of its project.json, else the name of its
    main clone (the default init imports with; a linked worktree has its own directory name)."""
    found = projectcfg.project_config(repo, mapped=False)
    try:
        data = json.loads(((found.config_dir if found else repo / LOOME_DIRNAME / CONFIG_NAME)
                           / "project.json").read_text(encoding="utf-8"))
        slug = (data.get("delivery") or {}).get("project")
    except (OSError, ValueError, AttributeError):
        slug = None
    if slug:
        return slug
    common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    main = Path(common).parent if common and Path(common).name == ".git" else repo
    return main.name


def _record_count(text: str | None) -> int:
    return sum(1 for line in (text or "").splitlines() if line.startswith('{"') and '"type": "head"' in line)


def _head_ids(text: str | None) -> list[str]:
    out: list[str] = []
    for line in (text or "").splitlines():
        if line.startswith('{"') and '"type": "head"' in line:
            try:
                item = json.loads(line)
                if item.get("type") == "head" and isinstance(item.get("id"), str):
                    out.append(item["id"])
            except ValueError:
                pass
    return out


def _all_promoted_to_shared(user: Scope, ids: list[str]) -> bool:
    """True when every previously user-exported head ID still exists in the store as a shared work_item."""
    if not ids:
        return False
    code, res = _store(user, "get", *ids, "--fields", "id,kind,visibility")
    if code != 0 or not res.get("ok"):
        return False
    rows = res["data"] if isinstance(res.get("data"), list) else [res.get("data")]
    return (len(rows) == len(ids)
            and all(isinstance(r, dict) and r.get("kind") == "work_item" and r.get("visibility") == "shared"
                    for r in rows))


def is_project_repo(repo: Path) -> bool:
    """A config repo of the project kind: a committed .loome/config/ (or its config in the central
    place), no repo install of its own."""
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


def central_repo(user: Scope) -> Path | None:
    """The central repo (`central_dir` of the environment record): every project's shared records."""
    central = extensions.environment(user.root).get("central_dir")
    return Path(central) if central and (Path(central) / ".git").exists() else None


def central_rel(slug: str) -> str:
    return f"{CENTRAL_DIRNAME}/{slug}/{CENTRAL_RECORDS_NAME}"


def _is_central_records(rel: str) -> bool:
    parts = rel.split("/")
    return (len(parts) == 4 and parts[0] == LOOME_DIRNAME and parts[1] == "projects" and _safe_slug(parts[2])
            and parts[3] == CENTRAL_RECORDS_NAME)


def _is_person_data_file(rel: str) -> bool:
    return rel == USER_RECORDS or rel in PERSON_CALLBACK_FILES


def _is_records_file(rel: str, central: bool = False) -> bool:
    """A records file a records-only sync owns: the user part, callback data, or in the central repo a project part."""
    return _is_person_data_file(rel) or (central and _is_central_records(rel))


def _parse_jsonl_text(text: str) -> list[dict]:
    out: list[dict] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _read_jsonl_safe(path: Path) -> list[dict]:
    if path.is_symlink() or not path.is_file():
        return []
    try:
        return _parse_jsonl_text(path.read_text(encoding="utf-8"))
    except OSError:
        return []


def _merge_callback_rows(
    rows_a: list[dict],
    rows_b: list[dict],
    key_fields: tuple[str, ...],
    sort_fields: tuple[str, ...],
) -> list[dict]:
    merged: dict[str, dict] = {}
    for row in [*rows_a, *rows_b]:
        if not isinstance(row, dict):
            continue
        key = None
        for f in key_fields:
            val = row.get(f)
            if isinstance(val, str) and val.strip():
                key = f"{f}:{val.strip()}"
                break
        if key is None:
            key = "raw:" + json.dumps(row, sort_keys=True, ensure_ascii=False)
        existing = merged.get(key)
        if existing is None:
            merged[key] = row
        else:
            existing_sort = tuple(str(existing.get(f) or "") for f in sort_fields)
            row_sort = tuple(str(row.get(f) or "") for f in sort_fields)
            if row_sort < existing_sort:
                merged[key] = row
    return sorted(merged.values(), key=lambda r: tuple(str(r.get(f) or "") for f in sort_fields))


def _dump_jsonl_rows(rows: list[dict]) -> bytes:
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows).encode("utf-8")


def _merge_callback_conflict(repo: Path, rel: str) -> bool:
    """Resolve a git rebase conflict on a private callback JSONL file by deterministic union merge."""
    spec = next((s for s in PERSON_CALLBACK_SPECS if s[0] == rel), None)
    if spec is None or _linked(repo, rel) or not _inside((repo / rel).parent, repo):
        return False
    _, key_fields, sort_fields, _lock_name = spec
    ours_p = git(repo, "show", f":2:{rel}")
    theirs_p = git(repo, "show", f":3:{rel}")
    if ours_p.returncode != 0 and theirs_p.returncode != 0:
        return False
    ours_rows = _parse_jsonl_text(ours_p.stdout) if ours_p.returncode == 0 else []
    theirs_rows = _parse_jsonl_text(theirs_p.stdout) if theirs_p.returncode == 0 else []
    merged = _merge_callback_rows(ours_rows, theirs_rows, key_fields, sort_fields)
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    os.chmod((repo / rel).parent, 0o700)
    write_atomic(repo / rel, _dump_jsonl_rows(merged), mode=0o600)
    return True


def _sync_sent_receipts_to_handoff(user: Scope, state_root: Path) -> list[str]:
    """Reflect synced `sent` relay receipts into `<state-root>/handoff/sent.jsonl`."""
    core_dir = user.root / "core"
    handoff_dir = core_dir / "handoff"
    relay_mod_path = handoff_dir / "relay.py"
    for p in (core_dir, handoff_dir, relay_mod_path):
        if p.is_symlink():
            return [f"{p}: refusing symlinked callback relay path"]
    if not relay_mod_path.is_file():
        return []
    try:
        resolved_root = user.root.resolve(strict=True)
        resolved_mod = relay_mod_path.resolve(strict=True)
    except OSError as exc:
        return [f"cannot resolve callback relay module {relay_mod_path}: {exc}"]
    if not resolved_mod.is_relative_to(resolved_root):
        return [f"{relay_mod_path}: resolves outside loome root {user.root}"]
    import importlib.util  # noqa: PLC0415
    root_str = str(user.root)
    added_root = root_str not in sys.path
    if added_root:
        sys.path.insert(0, root_str)
    try:
        spec = importlib.util.spec_from_file_location("loome_sync_callback_relay", resolved_mod)
        if spec is None or spec.loader is None:
            return [f"failed to load callback relay module from {relay_mod_path}"]
        mod = importlib.util.module_from_spec(spec)
        previous = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            spec.loader.exec_module(mod)
        finally:
            sys.dont_write_bytecode = previous
        fn = getattr(mod, "sync_sent_receipts_to_handoff", None)
        if not callable(fn):
            return [f"{relay_mod_path}: missing sync_sent_receipts_to_handoff()"]
        fn(state_root)
        return []
    except Exception as exc:  # noqa: BLE001 - surface error to sync problems without aborting other repos
        return [f"callback relay receipt sync failed: {exc}"]
    finally:
        if added_root and root_str in sys.path:
            sys.path.remove(root_str)


@contextmanager
def _callback_state_lock(state_cb_dir: Path, lock_name: str):
    """Acquire `.archive.lock` or `.relay.lock` under `<state-root>/callbacks/` (0700/0600, O_NOFOLLOW)."""
    if state_cb_dir.is_symlink():
        raise LoomeError(f"{state_cb_dir}: refusing symlinked callbacks directory")
    state_cb_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(state_cb_dir, 0o700)
    lock_file = state_cb_dir / lock_name
    if lock_file.is_symlink():
        raise LoomeError(f"{lock_file}: refusing symlinked callback lock file")
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(lock_file), flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _sniff_relay_image_bytes(data: bytes) -> bool:
    if not isinstance(data, (bytes, bytearray)) or len(data) < 4:
        return False
    buf = bytes(data[:16])
    return (
        buf.startswith(b"\x89PNG\r\n\x1a\n")
        or buf.startswith(b"\xff\xd8\xff")
        or buf[:6] in (b"GIF87a", b"GIF89a")
        or (len(buf) >= 12 and buf[:4] == b"RIFF" and buf[8:12] == b"WEBP")
        or buf[:2] == b"BM"
    )


def _safe_relay_media_rel(rel: str) -> tuple[str, str] | None:
    """Validate `<relay_id>/<filename>` strictly (no traversal, dotfiles, control chars, or non-images)."""
    if not isinstance(rel, str) or "\x00" in rel or "\\" in rel:
        return None
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in rel):
        return None
    parts = rel.split("/")
    if len(parts) != 2:
        return None
    rid, name = parts
    if not rid or not name or rid.startswith(".") or name.startswith("."):
        return None
    if ".." in rid or ".." in name:
        return None
    if len(rid) < 4 or len(rid) > 80:
        return None
    if not all(c.isalnum() or c in "_.-" for c in rid):
        return None
    if os.path.splitext(name)[1].lower() not in RELAY_MEDIA_EXTS:
        return None
    return rid, name


def _relay_sent_ids(state_root: Path) -> set[str]:
    """Return relay_ids confirmed sent in `relay_receipts.jsonl` or `handoff/sent.jsonl`."""
    r_rows = _read_jsonl_safe(state_root / CALLBACKS_RELAY_RECEIPTS_REL)
    sent_ids = {
        str(r.get("relay_id") or "").strip()
        for r in r_rows
        if isinstance(r, dict) and r.get("status") == "sent" and r.get("relay_id")
    }
    h_rows = _read_jsonl_safe(state_root / "handoff" / "sent.jsonl")
    sent_ids.update(
        str(r.get("relay_id") or "").strip()
        for r in h_rows
        if isinstance(r, dict) and r.get("relay_id")
    )
    return sent_ids


def _pending_relay_ids(state_root: Path) -> set[str]:
    """Return relay_ids present in `relay_queue.jsonl` without a confirmed `sent` receipt."""
    q_rows = _read_jsonl_safe(state_root / CALLBACKS_RELAY_QUEUE_REL)
    sent_ids = _relay_sent_ids(state_root)
    return {
        str(q.get("relay_id") or "").strip()
        for q in q_rows
        if isinstance(q, dict) and q.get("relay_id") and str(q.get("relay_id")).strip() not in sent_ids
    }


def _relay_git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Clean env for relay-media git subprocesses: strip repo-local GIT_* vars and mark ACTIVE."""
    env = {**_clean_env(), ACTIVE: "1"}
    env.setdefault("GIT_AUTHOR_NAME", "loome-sync")
    env.setdefault("GIT_AUTHOR_EMAIL", "loome-sync@localhost")
    env.setdefault("GIT_COMMITTER_NAME", "loome-sync")
    env.setdefault("GIT_COMMITTER_EMAIL", "loome-sync@localhost")
    if extra:
        env.update(extra)
    return env


def _relay_git(repo: Path, *args: str, text: bool = True,
               extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=text, check=False,
        env=_relay_git_env(extra_env), stdin=subprocess.DEVNULL,
    )


def _git_has_remote(repo: Path, remote: str = "origin") -> bool:
    p = _relay_git(repo, "remote", "get-url", remote)
    return p.returncode == 0 and bool(p.stdout.strip())


def _git_ref_oid(repo: Path, ref: str) -> str | None:
    p = _relay_git(repo, "rev-parse", "--verify", "--quiet", ref)
    if p.returncode != 0:
        return None
    oid = p.stdout.strip()
    return oid if oid else None


def _git_ref_exists(repo: Path, ref: str) -> bool:
    return _git_ref_oid(repo, ref) is not None


def _list_tree_blobs(repo: Path, ref: str) -> dict[str, str]:
    """Return `{rel_path: blob_sha}` for a git ref."""
    return {rel: sha for rel, (sha, _size) in _list_tree_blobs_sized(repo, ref).items()}


def _list_tree_blobs_sized(repo: Path, ref: str) -> dict[str, tuple[str, int]]:
    """Return `{rel_path: (blob_sha, byte_size)}` for a git ref using `ls-tree -r -l`."""
    p = _relay_git(repo, "ls-tree", "-r", "-l", ref)
    if p.returncode != 0:
        return {}
    out: dict[str, tuple[str, int]] = {}
    for line in p.stdout.splitlines():
        if "\t" not in line:
            continue
        meta, rel = line.split("\t", 1)
        fields = meta.split()
        if len(fields) >= 4 and fields[1] == "blob":
            try:
                size = int(fields[3])
            except ValueError:
                continue
            out[rel] = (fields[2], size)
    return out


def _read_local_relay_file(fpath: Path) -> bytes | None:
    """Read a local non-symlink regular relay media file with O_NOFOLLOW and size cap."""
    import stat as stat_mod  # noqa: PLC0415

    if fpath.is_symlink():
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(fpath), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > RELAY_MEDIA_MAX_BYTES:
            return None
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            data = fh.read(RELAY_MEDIA_MAX_BYTES + 1)
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    if not data or len(data) > RELAY_MEDIA_MAX_BYTES or not _sniff_relay_image_bytes(data):
        return None
    return data


def _is_missing_remote_ref_error(stderr: str) -> bool:
    low = (stderr or "").lower()
    return "couldn't find remote ref" in low or "does not appear to be a git ref" in low or "no such ref" in low


def _build_orphan_relay_commit(repo: Path, desired_blobs: dict[str, str], local_ref: str) -> tuple[str | None, str | None]:
    """Create a single-commit orphan tree in `local_ref` using an isolated temp GIT_INDEX_FILE."""
    with tempfile.NamedTemporaryFile(prefix="loome-relay-media-idx-", delete=False) as tf:
        idx_path = tf.name
    try:
        os.unlink(idx_path)
        idx_env = {"GIT_INDEX_FILE": idx_path}
        for rel, bsha in sorted(desired_blobs.items()):
            ui = _relay_git(
                repo, "update-index", "--add", "--cacheinfo", f"100644,{bsha},{rel}",
                extra_env=idx_env,
            )
            if ui.returncode != 0:
                return None, f"relay media update-index failed for {rel}: {ui.stderr.strip()}"
        wt = _relay_git(repo, "write-tree", extra_env=idx_env)
        if wt.returncode != 0 or not wt.stdout.strip():
            return None, f"relay media write-tree failed: {wt.stderr.strip()}"
        tree_sha = wt.stdout.strip()
        msg = f"loome relay-media snapshot ({len(desired_blobs)} file(s))"
        # No -p flag => strictly an orphan commit (never shares history with main).
        ct = _relay_git(repo, "commit-tree", tree_sha, "-m", msg, extra_env=idx_env)
        if ct.returncode != 0 or not ct.stdout.strip():
            return None, f"relay media commit-tree failed: {ct.stderr.strip()}"
        commit_sha = ct.stdout.strip()
        ur = _relay_git(repo, "update-ref", local_ref, commit_sha)
        if ur.returncode != 0:
            return None, f"relay media update-ref failed: {ur.stderr.strip()}"
        return commit_sha, None
    finally:
        try:
            os.unlink(idx_path)
        except OSError:
            pass


def _sync_relay_media(
    user: Scope,
    repo: Path,
    *,
    export: bool = True,
    pull: bool = True,
    push: bool = True,
) -> tuple[list[str], list[str]]:
    """Sync `<state-root>/callbacks/relay_media/` with `env_repo`'s orphan branch `loome/relay-media`.

    Uses git plumbing and a temporary index file so `env_repo`'s working tree and `main` history
    are never disturbed or polluted with binary blobs.
    """
    import shutil  # noqa: PLC0415

    state_root = resolve_state_root(user)[0]
    state_cb_dir = state_root / CALLBACKS_DIRNAME
    rm_root = state_cb_dir / RELAY_MEDIA_DIRNAME
    if state_cb_dir.is_symlink() or rm_root.is_symlink():
        return [], [f"{rm_root}: refusing symlinked relay_media directory"]

    notes: list[str] = []
    errors: list[str] = []
    has_remote = _git_has_remote(repo, "origin")
    remote_ref = f"refs/remotes/origin/{RELAY_MEDIA_BRANCH}"
    local_ref = f"refs/heads/{RELAY_MEDIA_BRANCH}"

    if not has_remote and not rm_root.is_dir() and not _git_ref_exists(repo, local_ref):
        return notes, errors

    fetched_oid: str | None = _git_ref_oid(repo, remote_ref) if has_remote else None
    fetch_ok = not has_remote or not pull

    if has_remote and pull:
        fetch_res = _relay_git(
            repo, "fetch", "--no-tags", "origin",
            f"+refs/heads/{RELAY_MEDIA_BRANCH}:{remote_ref}",
        )
        if fetch_res.returncode == 0:
            fetched_oid = _git_ref_oid(repo, remote_ref)
            fetch_ok = True
        elif _is_missing_remote_ref_error(fetch_res.stderr):
            # Missing remote branch is expected before any media has been relayed; clear any stale tracking ref.
            _relay_git(repo, "update-ref", "-d", remote_ref)
            fetched_oid = None
            fetch_ok = True
        else:
            # Offline or network error: degrade gracefully without pushing over stale refs.
            notes.append(f"relay media fetch skipped (offline/unavailable: {fetch_res.stderr.strip()[:120]})")
            fetch_ok = False

    source_ref = remote_ref if _git_ref_exists(repo, remote_ref) else (
        None if has_remote else (local_ref if _git_ref_exists(repo, local_ref) else None)
    )
    remote_sized = _list_tree_blobs_sized(repo, source_ref) if source_ref else {}
    remote_blobs = {rel: sha for rel, (sha, _size) in remote_sized.items()}

    # Hold `.relay.lock` ONLY for local state reads, materialization, pruning, and snapshot
    # (never across slow network git fetch/push).
    with _callback_state_lock(state_cb_dir, ".relay.lock"):
        pending_ids = _pending_relay_ids(state_root)
        sent_ids = _relay_sent_ids(state_root)

        # 1. Materialize pending un-acked blobs from orphan branch into local relay_media/.
        pulled_count = 0
        for rel, (blob_sha, blob_size) in sorted(remote_sized.items()):
            parsed = _safe_relay_media_rel(rel)
            if parsed is None:
                continue
            rid, name = parsed
            if rid not in pending_ids:
                continue
            if blob_size <= 0 or blob_size > RELAY_MEDIA_MAX_BYTES:
                continue
            dest = rm_root / rid / name
            if dest.is_symlink() or dest.parent.is_symlink():
                continue
            if dest.is_file():
                continue
            cat = _relay_git(repo, "cat-file", "blob", blob_sha, text=False)
            if cat.returncode != 0:
                continue
            data = cat.stdout
            if not data or len(data) > RELAY_MEDIA_MAX_BYTES or not _sniff_relay_image_bytes(data):
                continue
            state_cb_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(state_cb_dir, 0o700)
            rm_root.mkdir(parents=True, exist_ok=True)
            os.chmod(rm_root, 0o700)
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(dest.parent, 0o700)
            fd, tmp_name = tempfile.mkstemp(prefix=f".{name}.", dir=str(dest.parent))
            fd_owned = True
            try:
                os.chmod(tmp_name, 0o600)
                with os.fdopen(fd, "wb") as fh:
                    fd_owned = False
                    fh.write(data)
                os.replace(tmp_name, dest)
                os.chmod(dest, 0o600)
                pulled_count += 1
            except BaseException as exc:
                if fd_owned:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                if isinstance(exc, OSError):
                    errors.append(f"materialize {rid}/{name}: {exc}")
                else:
                    raise
        if pulled_count:
            notes.append(f"materialized {pulled_count} relay media file(s) from {RELAY_MEDIA_BRANCH}")

        # 2. Prune local relay_media dirs for acked (non-pending) relay items; ignore dot-prefixed staging dirs.
        if rm_root.is_dir():
            for child in list(rm_root.iterdir()):
                if child.name.startswith(".") or child.is_symlink() or not child.is_dir():
                    continue
                if child.name in sent_ids or child.name not in pending_ids:
                    shutil.rmtree(child, ignore_errors=True)

        if not export or (not has_remote and not rm_root.is_dir() and not remote_blobs):
            return notes, errors

        # 3. Collect currently pending local relay media files (O_NOFOLLOW, <=1 MiB, valid magic bytes).
        local_blobs: dict[str, str] = {}
        if rm_root.is_dir():
            for rid_dir in sorted(rm_root.iterdir()):
                if rid_dir.name.startswith(".") or rid_dir.is_symlink() or not rid_dir.is_dir():
                    continue
                if rid_dir.name not in pending_ids:
                    continue
                for fpath in sorted(rid_dir.iterdir()):
                    if fpath.name.startswith(".") or fpath.is_symlink() or not fpath.is_file():
                        continue
                    rel = f"{rid_dir.name}/{fpath.name}"
                    if _safe_relay_media_rel(rel) is None:
                        continue
                    data = _read_local_relay_file(fpath)
                    if data is None:
                        continue
                    hp = subprocess.run(
                        ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
                        input=data, capture_output=True, check=False,
                        env=_relay_git_env(),
                    )
                    if hp.returncode == 0 and hp.stdout:
                        local_blobs[rel] = hp.stdout.decode("ascii", errors="ignore").strip()

    def _merge_desired(base_remote: dict[str, str]) -> dict[str, str]:
        merged = dict(local_blobs)
        # Preserve ALL remote blobs unless confirmed sent (prevents clobbering other hosts' pending items).
        for rel, bsha in base_remote.items():
            parsed = _safe_relay_media_rel(rel)
            if parsed is None:
                continue
            if parsed[0] in sent_ids:
                continue
            merged.setdefault(rel, bsha)
        return merged

    desired_blobs = _merge_desired(remote_blobs)
    if desired_blobs == remote_blobs or (not desired_blobs and not remote_blobs):
        return notes, errors

    commit_sha, build_err = _build_orphan_relay_commit(repo, desired_blobs, local_ref)
    if build_err is not None or commit_sha is None:
        if build_err:
            errors.append(build_err)
        return notes, errors

    if not has_remote or not push or not fetch_ok:
        return notes, errors

    # Push orphan branch with --force-with-lease (NEVER bare --force, NEVER main), one retry on lease conflict.
    for attempt in range(2):
        lease_arg = f"--force-with-lease=refs/heads/{RELAY_MEDIA_BRANCH}:{fetched_oid or ''}"
        push_res = _relay_git(
            repo, "push", lease_arg, "origin",
            f"{local_ref}:refs/heads/{RELAY_MEDIA_BRANCH}",
        )
        if push_res.returncode == 0:
            _relay_git(repo, "update-ref", remote_ref, commit_sha)
            notes.append(f"pushed {len(desired_blobs)} relay media file(s) to {RELAY_MEDIA_BRANCH}")
            break
        if attempt == 0 and (pull or push):
            refetch = _relay_git(
                repo, "fetch", "--no-tags", "origin",
                f"+refs/heads/{RELAY_MEDIA_BRANCH}:{remote_ref}",
            )
            if refetch.returncode == 0:
                fetched_oid = _git_ref_oid(repo, remote_ref)
                new_remote = _list_tree_blobs(repo, remote_ref)
                desired_blobs = _merge_desired(new_remote)
                if desired_blobs == new_remote:
                    break
                commit_sha, build_err = _build_orphan_relay_commit(repo, desired_blobs, local_ref)
                if build_err is not None or commit_sha is None:
                    if build_err:
                        errors.append(build_err)
                    break
                continue
        errors.append(f"relay media push to {RELAY_MEDIA_BRANCH} failed: {push_res.stderr.strip()[-200:]}")
        break
    return notes, errors


def _sync_person_callbacks(
    user: Scope,
    repo: Path,
    *,
    export: bool = True,
    pull: bool = True,
    push: bool = True,
) -> tuple[bool, list[str], list[str]]:
    """Union-merge private callback archive/relay JSONL files between `<state-root>/callbacks/` and `env_repo`."""
    state_root = resolve_state_root(user)[0]
    state_cb_dir = state_root / CALLBACKS_DIRNAME
    if state_cb_dir.is_symlink():
        return False, [], [f"{state_cb_dir}: refusing symlinked callbacks directory"]

    changed = False
    notes: list[str] = []
    errors: list[str] = []
    receipts_updated = False

    for rel, key_fields, sort_fields, lock_name in PERSON_CALLBACK_SPECS:
        repo_file = repo / rel
        state_file = state_root / rel
        if _linked(repo, rel) or not _inside(repo_file.parent, repo):
            errors.append(f"{repo_file}: a symlink or outside the repo; not read or written")
            continue
        if state_file.is_symlink():
            errors.append(f"{state_file}: refusing symlinked callback state file")
            continue

        # Fast-path skip when neither side has any file yet (avoids creating empty callbacks/ dir).
        if not repo_file.is_file() and not state_file.is_file():
            continue

        with _callback_state_lock(state_cb_dir, lock_name):
            repo_rows = _read_jsonl_safe(repo_file)
            local_rows = _read_jsonl_safe(state_file)
            if not repo_rows and not local_rows and not repo_file.is_file():
                continue

            merged = _merge_callback_rows(local_rows, repo_rows, key_fields, sort_fields)
            if merged != local_rows and merged:
                write_atomic(state_file, _dump_jsonl_rows(merged), mode=0o600)
                notes.append(f"synced {len(merged)} entry(s) into {state_file.name}")
                if rel == CALLBACKS_RELAY_RECEIPTS_REL:
                    receipts_updated = True

            if export and (merged != repo_rows) and (merged or repo_file.is_file()):
                repo_file.parent.mkdir(parents=True, exist_ok=True)
                os.chmod(repo_file.parent, 0o700)
                write_atomic(repo_file, _dump_jsonl_rows(merged), mode=0o600)
                changed = True

    if receipts_updated or (state_root / CALLBACKS_RELAY_RECEIPTS_REL).is_file():
        errors.extend(_sync_sent_receipts_to_handoff(user, state_root))

    rm_notes, rm_errors = _sync_relay_media(user, repo, export=export, pull=pull, push=push)
    notes.extend(rm_notes)
    errors.extend(rm_errors)

    return changed, notes, errors


def _safe_slug(slug: str) -> bool:
    return (bool(slug) and slug not in (".", "..") and not slug.startswith(".")
            and not any(c in slug for c in "/\\\0"))


def central_files(repo: Path) -> list[str]:
    """The central repo's records files that exist or are tracked (what its commits may hold)."""
    found = {rel for rel in git(repo, "ls-files", "--", CENTRAL_DIRNAME).stdout.splitlines()
             if _is_central_records(rel)}
    base = repo / CENTRAL_DIRNAME
    if base.is_dir() and not any(p.is_symlink() for p in (base, base.parent)):
        found |= {central_rel(d.name) for d in base.iterdir()
                  if d.is_dir() and not d.is_symlink() and _safe_slug(d.name)
                  and (d / CENTRAL_RECORDS_NAME).is_file()}
    return sorted(found)


def _linked(repo: Path, rel: str) -> bool:
    """A path component of repo/rel is a symlink (or the repo's own directory is): not to be used."""
    parts = rel.split("/")
    chain = [repo.joinpath(*parts[:i]) for i in range(1, len(parts) + 1)]
    return any(p.is_symlink() for p in chain + ([repo] if len(parts) == 1 else []))


def check_central(user: Scope, central: Path, extra=()) -> Path:
    """`--central` must be a directory of its own: not the env repo, a restored clone, a project
    repo (a committed `.loome/config/`) or `extra`, and not inside or around any of them."""
    central = central.expanduser().resolve()
    if not central.is_dir():
        raise LoomeError(f"--central {central}: not a directory")
    managed = (user.local / "central").resolve() in central.parents  # made by `sync --central-from`
    if not managed and (central / LOOME_DIRNAME / CONFIG_NAME).is_dir():
        raise LoomeError(f"--central {central}: has a committed .loome/config/, so it is a project repo; "
                         "the central repo is a separate checkout")
    try:
        clones = json.loads((user.local / "restored-clones.json").read_text(encoding="utf-8"))["clones"]
    except (OSError, ValueError, KeyError, TypeError):
        clones = []
    others = [extensions.environment(user.root).get("person_dir"), *clones, *extra]
    for other in others:
        if not other:
            continue
        o = Path(other).expanduser().resolve()
        if o == central or o in central.parents or central in o.parents:
            raise LoomeError(f"--central {central} equals or overlaps {o} (the env repo, a restored clone "
                             "or the project repo); the central repo is a separate checkout")
    return central


def record_central(user: Scope, central: Path, slug: str | None = None) -> None:
    """Record `central_dir` (and the project's `central_slug`, when known) in the environment record
    (what restore --central does)."""
    path = user.root / LOCAL_NAME / extensions.ENVIRONMENT_FILE
    data = extensions.environment(user.root)
    data["central_dir"] = str(central)
    if slug:
        data["central_slug"] = slug
    write_atomic(path, dump_json(data))


def _default_remote_branch(repo: Path) -> str | None:
    remote = git(repo, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD").stdout.strip()
    if remote:
        return remote
    for guess in ("origin/main", "origin/master"):
        if git(repo, "rev-parse", "-q", "--verify", f"refs/remotes/{guess}").returncode == 0:
            return guess
    return None


def _remote_slug(repo: Path, remote: str) -> str | None:
    """The slug whose config the remote default branch already holds under .loome/projects/ (a fresh
    machine after the config moved); the one named like the project when there are several."""
    slugs = projectcfg.remote_config_slugs(repo, remote)
    if len(slugs) == 1:
        return slugs[0]
    if len(slugs) > 1:
        own = project_slug(repo)
        if own in slugs:
            return own
        raise LoomeError(f"--central-from {repo}: {remote} holds the config of several projects "
                         f"({', '.join(slugs)}) and none is named like this repo; nothing was set up")
    return None


def setup_central(user: Scope, repo: Path, out, force: bool = False) -> Path:
    """`--central-from REPO`: a linked worktree of REPO under the user state, on a local branch that
    tracks the remote default branch (never REPO's own checkout of it), recorded as `central_dir`.
    REPO also gets loome's sync hooks, so the branch guard applies to its commits."""
    repo = Path(repo).expanduser().resolve()
    top = git(repo, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        raise LoomeError(f"--central-from {repo}: not a git repo")
    repo = Path(top.stdout.strip())
    slug = project_slug(repo)
    remote = _default_remote_branch(repo)
    if not remote:
        if not _safe_slug(slug):
            raise LoomeError(f"--central-from {repo}: project slug {slug!r} is not a usable directory name")
        raise LoomeError(f"--central-from {repo}: no remote default branch found "
                         "(`git remote set-head origin -a` names it)")
    fetched = git(repo, "fetch", "-q", remote.split("/", 1)[0])
    if fetched.returncode != 0:
        raise LoomeError(f"--central-from {repo}: fetching {remote.split('/', 1)[0]} failed "
                         f"({fetched.stderr.strip()[-200:]}); nothing was set up")
    slug = _remote_slug(repo, remote) or slug
    if not _safe_slug(slug):
        raise LoomeError(f"--central-from {repo}: project slug {slug!r} is not a usable directory name")
    recorded = central_repo(user)
    if recorded is not None and not force and _common_dir(recorded) != _common_dir(repo):
        raise LoomeError(f"--central-from {repo}: this install's central place {recorded} belongs to "
                         "another project, and one install has one central place; pass --force-central "
                         "to switch it (the other project's records and config then stop syncing here)")
    dest = user.local / "central" / slug
    git(repo, "worktree", "prune")
    if (dest / ".git").exists():
        if _common_dir(dest) != _common_dir(repo) or upstream(dest) != remote:
            raise LoomeError(f"{dest} exists but is not a worktree of {repo} tracking {remote}; "
                             "move it away and rerun")
        print(f"central worktree {dest}: exists", file=out)
    else:
        if dest.exists() and any(dest.iterdir()):
            raise LoomeError(f"{dest} exists and is not a worktree; move it away")
        dest.parent.mkdir(parents=True, exist_ok=True)
        branch = CENTRAL_BRANCH
        if git(repo, "rev-parse", "-q", "--verify", f"refs/heads/{branch}").returncode == 0:
            tracks = git(repo, "rev-parse", "--abbrev-ref", f"{branch}@{{u}}").stdout.strip()
            ahead = git(repo, "rev-list", "--count", f"{remote}..{branch}").stdout.strip()
            if tracks != remote or ahead != "0":
                why = (f"does not track {remote}" if tracks != remote else f"has {ahead} unpushed commit(s)")
                raise LoomeError(f"the branch {branch} already exists in {repo} and {why}; rename or "
                                 "delete it (or push its commits), then rerun")
            p = git(repo, "worktree", "add", str(dest), branch)
        else:
            p = git(repo, "worktree", "add", "--track", "-b", branch, str(dest), remote)
        if p.returncode != 0:
            raise LoomeError(f"cannot create the central worktree {dest}: {p.stderr.strip()[-300:]}")
        print(f"central worktree {dest}: branch {branch} tracking {remote}", file=out)
    for note in install_hooks(repo):
        print(f"NOTE    {note}", file=out)
    record_central(user, dest, slug)
    return dest


def upstream(repo: Path) -> str | None:
    p = git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    return p.stdout.strip() if p.returncode == 0 and p.stdout.strip() else None


def _store(user: Scope, *args: str) -> tuple[int, dict]:
    db = resolve_state_root(user)[0] / "data" / "loome.db"
    script = user.root / "core" / "store" / "loome_data.py"
    # A neutral cwd: the store notes the git branch of its cwd on versions it is asked to write.
    p = subprocess.run([sys.executable, "-B", str(script), "--db", str(db), *args],
                       capture_output=True, text=True, env={**_clean_env(), ACTIVE: "1"},
                       stdin=subprocess.DEVNULL, cwd=tempfile.gettempdir())
    try:
        data = json.loads(p.stdout)
    except ValueError:
        data = {"ok": False, "error": {"message": (p.stdout + p.stderr).strip()[-300:]}}
    return p.returncode, data


def store_exists(user: Scope) -> bool:
    return (resolve_state_root(user)[0] / "data" / "loome.db").is_file()


def _records_core(user: Scope, repo: Path, part: str, slug: str | None = None,
                  export: bool = True, rel: str | None = None,
                  pattern: str | None = None, merge: bool = True) -> tuple[bool, list[str], list[str]]:
    """Merge the repo's records file into the store (merge=True), then (export=True) write the
    store's part back. Returns (file changed, info notes, errors). `rel` names another file for a
    project part (the central repo's projects/<slug>/...) and `pattern` the merge driver's pattern
    for it."""
    rel = rel or (USER_RECORDS if part == "user" else PROJECT_RECORDS)
    path = repo / rel
    notes: list[str] = []
    # A committed link could send the export outside the repo: the file must be the repo's own.
    if _linked(repo, rel) or not _inside(path.parent, repo):
        return False, notes, [f"{path}: a symlink or outside the repo; not read or written"]
    if not store_exists(user):
        if not path.is_file():
            return False, notes, []  # no records anywhere yet
        code, res = _store(user, "init")
        if code != 0:
            return False, notes, [f"cannot create the data store: {res.get('error')}"]
    if merge:
        if path.is_file():
            code, res = _store(user, "merge", str(path), *(["--include-private"] if part == "user" else []))
            if code != 0 or not res.get("ok"):
                return False, notes, [f"{path}: not merged ({(res.get('error') or {}).get('message')})"]
            d = res["data"]
            if d.get("added") or d.get("fast_forwarded"):
                notes.append(f"{len(d.get('added', []))} record(s) added and "
                             f"{len(d.get('fast_forwarded', []))} updated from {path}")
            if d.get("conflicts"):
                notes.append(f"{len(d['conflicts'])} record(s) changed on both sides: settle them with "
                             "`loome data conflicts` and `loome data resolve`")
        # The merge driver for this file, clone-local (store_merge.setup; tracked files untouched).
        _store(user, "setup-merge", "--repo", str(repo), "--pattern", pattern or rel)
    if not export:
        return False, notes, []
    slug = slug or project_slug(repo)
    flag = ["--user"] if part == "user" else ["--project", slug]
    before = path.read_text(encoding="utf-8") if path.is_file() else None
    if _record_count(before):
        # Never empty a file that holds records unless (for --user) every prior record was
        # promoted from private to shared in this store.
        p = subprocess.run([sys.executable, "-B", str(user.root / "core/store/loome_data.py"), "--db",
                            str(resolve_state_root(user)[0] / "data" / "loome.db"), "export", *flag,
                            "--stable"], capture_output=True, text=True,
                           env={**_clean_env(), ACTIVE: "1"}, stdin=subprocess.DEVNULL)
        if p.returncode == 0 and not _record_count(p.stdout):
            if not (part == "user" and _all_promoted_to_shared(user, _head_ids(before))):
                return False, notes, [f"{path}: the store has none of {'the user' if part == 'user' else slug}'s "
                                      "records, so the file was left as it is (check delivery.project in "
                                      ".loome/config/project.json)"]
    code, res = _store(user, "export", *flag, "--stable", "--out", str(path))
    if code != 0 or not res.get("ok"):
        return False, notes, [f"{path}: not exported ({(res.get('error') or {}).get('message')})"]
    return bool(res["data"].get("changed")), notes, []


def records(user: Scope, repo: Path, part: str, slug: str | None = None,
            export: bool = True, merge: bool = True) -> tuple[bool, list[str]]:
    """Merge the repo's records file into the store, then (export=True) write the store's part
    back. Returns (file changed, notes)."""
    changed, notes, errors = _records_core(user, repo, part, slug=slug, export=export, merge=merge)
    return changed, notes + errors


def central_slugs(user: Scope, central: Path) -> tuple[list[str], list[str]]:
    """(slugs to sync, errors): every slug the store's project part names, and every
    projects/<slug>/ of the central repo that already holds a records file."""
    slugs: set[str] = set()
    errors: list[str] = []
    if store_exists(user):
        code, res = _store(user, "projects")
        if code == 0 and res.get("ok") and isinstance(res.get("data"), list):
            slugs |= {s for s in res["data"] if isinstance(s, str)}
        else:
            errors.append(f"{central}: cannot list the store's projects "
                          f"({(res.get('error') or {}).get('message') or f'exit {code}'}); "
                          "only the slugs already in the central repo are synced")
    for rel in central_files(central):
        slugs.add(rel.split("/")[2])
    errors += [f"{central}: project slug {s!r} is not a usable directory name; its records are not "
               "synced there" for s in sorted(slugs) if not _safe_slug(s)]
    safe = sorted(s for s in slugs if _safe_slug(s))
    # Slugs that differ only in case would share one file on a case-insensitive filesystem.
    groups: dict[str, list[str]] = {}
    for s in safe:
        groups.setdefault(s.casefold(), []).append(s)
    clash = {s for g in groups.values() if len(g) > 1 for s in g}
    errors += [f"{central}: project slugs {', '.join(map(repr, g))} differ only in case; none of them is "
               "exported (rename one project)" for g in groups.values() if len(g) > 1]
    return [s for s in safe if s not in clash], errors


def _central_merge_only(user: Scope, central: Path) -> tuple[bool, list[str], list[str]]:
    """Merge every safe project slug of the central repo into the store without exporting.

    Returns (merge_failed, notes, errors). `errors` includes unsafe/case-clashing slug warnings
    from `central_slugs`, while `merge_failed` is True only when merging a slug file failed.
    """
    slugs, errors = central_slugs(user, central)
    notes: list[str] = []
    merge_failed = False
    for slug in slugs:
        _ch, n, e = _records_core(user, central, "project", slug=slug, export=False,
                                  rel=central_rel(slug), pattern=CENTRAL_PATTERN, merge=True)
        notes += [f"{slug}: {x}" for x in n]
        errors += e
        merge_failed |= bool(e)
    return merge_failed, notes, errors


def _central_export_only(user: Scope, central: Path) -> tuple[bool, list[str], list[str]]:
    """Export every safe project slug of the central repo from the store."""
    slugs, _slug_errors = central_slugs(user, central)
    changed, errors = False, []
    for slug in slugs:
        ch, _n, e = _records_core(user, central, "project", slug=slug, export=True,
                                  rel=central_rel(slug), pattern=CENTRAL_PATTERN, merge=False)
        changed |= ch
        errors += e
    return changed, [], errors


def _central_core(user: Scope, central: Path, export: bool = True,
                  merge: bool = True) -> tuple[bool, list[str], list[str]]:
    """records core for every project slug of the central repo: merge each projects/<slug>/
    records file into the store (merge=True), then (export=True) write the slug's part back."""
    changed, notes, errors = False, [], []
    merge_failed = False
    if merge:
        merge_failed, notes, errors = _central_merge_only(user, central)
    if export and not merge_failed:
        changed, _en, exp_errors = _central_export_only(user, central)
        errors += exp_errors
    return changed, notes, errors


def _central_conflicts(central: Path) -> int:
    return sum(_conflict_count(central / rel) for rel in central_files(central))


def _legacy_project_records(user: Scope, repo: Path, central: Path) -> tuple[list[str], list[str]]:
    """With a central repo, a project repo's own record files (`.loome/records.loome.jsonl`, and
    `.loome/projects/*/` of a branch) are only read: merged into the store, never written or
    staged. (notes, errors); nothing when there are none."""
    notes: list[str] = []
    errors: list[str] = []
    if (repo / PROJECT_RECORDS).is_file():
        _ch, n, e = _records_core(user, repo, "project", export=False)
        notes += n
        errors += e
    # A checkout (a branch) may also carry central-layout files: read them the same way.
    for rel in central_files(repo):
        if (repo / rel).is_file():
            _ch, n, e = _records_core(user, repo, "project", slug=rel.split("/")[2], export=False,
                                      rel=rel, pattern=CENTRAL_PATTERN)
            notes += n
            errors += e
    # One merge-driver block covers both layouts (each registration replaces the last).
    _store(user, "setup-merge", "--repo", str(repo), "--pattern", PROJECT_RECORDS,
           "--pattern", CENTRAL_PATTERN)
    return notes, errors


def _superseded(path: Path, central: Path) -> str:
    return (f"{path} is superseded by the central repo {central}; its records are merged into the "
            "store, and it can be deleted once the central repo is pushed")


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def _conflict_count(path: Path) -> int:
    if path.is_symlink() or not path.is_file():
        return 0
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return 0
    count = 0
    for line in lines:
        if not line.startswith('{"') or '"conflict"' not in line:
            continue
        try:
            if json.loads(line).get("type") == "conflict":
                count += 1
        except ValueError:
            pass
    return count


def _records_export_ok(path: Path) -> bool:
    """True when path is a complete, non-symlink JSONL export written by loome data."""
    if path.is_symlink() or not path.is_file():
        return False
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    counts = {"version": 0, "head": 0, "conflict": 0, "link_event": 0}
    versions: set[str] = set()
    head_refs: list[str] = []
    first, ended = True, False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if ended:
            return False
        try:
            item = json.loads(line)
        except ValueError:
            return False
        if not isinstance(item, dict):
            return False
        kind = item.get("type")
        if first:
            if kind != "meta" or item.get("schema") != 1:
                return False
            first = False
            continue
        if kind == "version":
            rev = item.get("rev")
            if not isinstance(rev, int) or isinstance(rev, bool) or rev < 1 or not isinstance(item.get("hash"), str):
                return False
            versions.add(item["hash"])
            counts["version"] += 1
        elif kind == "head":
            if not isinstance(item.get("head"), str):
                return False
            head_refs.append(item["head"])
            counts["head"] += 1
        elif kind == "conflict":
            if not all(k in item for k in ("id", "theirs", "detected_at")):
                return False
            counts["conflict"] += 1
        elif kind == "link_event":
            if not all(k in item for k in ("event_id", "src", "rel", "dst", "op", "removes", "device", "at")):
                return False
            counts["link_event"] += 1
        elif kind == "end":
            if item.get("counts") != counts:
                return False
            ended = True
        else:
            return False
    return not first and ended and all(h in versions for h in head_refs)


def unsynced(user: Scope) -> list[str]:
    """doctor: records the store has that a config repo's file does not hold (yet), or that
    a config repo's file holds that are not yet in the local store."""
    env_name = extensions.environment(user.root).get("env")
    central = central_repo(user)
    # (repo, part, records file, project slug); with a central repo the project repos hold none.
    targets = [(r, "user", USER_RECORDS, None) for r in [env_repo(user)] if r and env_name != "bot"]
    slug_errors: list[str] = []
    if central is not None and env_name != "bot":
        slugs, slug_errors = central_slugs(user, central)
        targets += [(central, "project", central_rel(s), s) for s in slugs]
    elif central is None:
        targets += [(r, "project", PROJECT_RECORDS, None) for r in project_repos(user)]
    if not targets and not slug_errors:
        return []
    has_store = store_exists(user)
    out = list(slug_errors)
    for repo, part, rel, slug in targets:
        path = repo / rel
        have = path.read_text(encoding="utf-8", errors="replace") if (
            not _linked(repo, rel) and _inside(path.parent, repo) and path.is_file()) else None
        have_count = _record_count(have)
        if not has_store:
            if have_count > 0:
                out.append(f"records not yet synced from {path} into the local store "
                           f"({have_count} record(s)); run `python3 {user.ref}/install/loome.py sync`")
            continue
        flag = ["--user"] if part == "user" else ["--project", slug or project_slug(repo)]
        p = subprocess.run([sys.executable, "-B", str(user.root / "core/store/loome_data.py"), "--db",
                            str(resolve_state_root(user)[0] / "data" / "loome.db"), "export", *flag,
                            "--stable"], capture_output=True, text=True,
                           env={**_clean_env(), ACTIVE: "1"}, stdin=subprocess.DEVNULL)
        if p.returncode != 0:
            continue
        want = p.stdout.rstrip("\n") + "\n"
        lines = want.count("\n") - 2  # minus the meta and end lines
        if have != want:
            if lines > 0:
                out.append(f"records not yet synced into {path} (the store's {slug or part} part: "
                           f"{lines} line(s)); run `python3 {user.ref}/install/loome.py sync`")
            elif have_count > 0:
                out.append(f"records not yet synced from {path} into the local store "
                           f"({have_count} record(s)); run `python3 {user.ref}/install/loome.py sync`")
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


def restore_command(user: Scope, repo: Path) -> str:
    from . import status  # noqa: PLC0415
    env_name = extensions.environment(user.root).get("env") or "local"
    launcher = status._source_launcher(status.source_checkout(user))
    return f"{launcher} restore --env {env_name} --person {shlex.quote(str(repo))}"


def _person_hashes(tree: Path) -> dict[str, str]:
    if not tree.is_dir():
        return {}
    out = {}
    for p in sorted(tree.rglob("*")):
        if p.is_symlink() or not p.is_file():
            continue
        rel = p.relative_to(tree).as_posix()
        if rel == USER_RECORDS or rel == CALLBACKS_DIRNAME or rel.startswith(f"{CALLBACKS_DIRNAME}/") \
                or ".git" in p.relative_to(tree).parts:
            continue
        out[rel] = sha256_file(p)
    return out


def _unapplied(source: Path, user: Scope) -> list[str]:
    """Person-layer items in env_repo that are not yet applied on this machine."""
    repo = env_repo(user)
    if repo is None:
        return []
    env_name = extensions.environment(user.root).get("env")
    if not env_name:
        return []
    landed = user.root / USER_NAME
    repo_h = _person_hashes(repo)
    landed_h = _person_hashes(landed)
    items: list[str] = []
    user_files = set(migrate.USER_FILES) if env_name == "local" else set()
    for rel in sorted(set(repo_h) | set(landed_h)):
        if rel in user_files:
            continue
        if env_name != "local" and rel.startswith("environments/") and rel != f"environments/{env_name}.json":
            continue  # other environment profiles (like local.json) do not apply on this machine
        if repo_h.get(rel) != landed_h.get(rel):
            kind = "removed" if rel not in repo_h else "added" if rel not in landed_h else "updated"
            items.append(f"{rel} ({kind})")
    if env_name == "local":
        from . import confmerge  # noqa: PLC0415
        try:
            _m, files = migrate.build_user(source, repo)
        except Exception:  # noqa: BLE001 - broken host settings are reported by migrate/doctor, not here
            files = {}
        for name in migrate.USER_FILES:
            theirs = migrate._load_json(repo / name)
            was = migrate._load_json(landed / name) if landed.is_dir() else None
            if theirs is None and was is None:
                continue
            mine = json.loads(files[name]) if name in files else {}
            # Use the last restored file (landed) as base: unapplied remote additions surface in
            # plan.keep and divergent host/repo edits in plan.conflicts, without flagging local
            # settings already captured by sync or already rendered onto this machine.
            plan = confmerge.Plan(theirs or {}, mine, was)
            for k in plan.keep:
                items.append(f"{name}: + {confmerge.label(k)}")
            for k in plan.conflicts:
                items.append(f"{name}: ~ {confmerge.label(k)}")
            b = confmerge.flatten(was)
            t = confmerge.flatten(theirs)
            m = confmerge.flatten(mine)
            for k in sorted(set(b) - set(t), key=lambda x: [str(p) for p in x]):
                # migrate.build_user omits loome-rendered connectors, posture, hosts, and policy
                # sections from mine, so removals under those keys also need restore to apply.
                if k in m or (k and k[0] in ("servers", "posture", "hosts", "extensions",
                                              "retention", "connectors", "enabled")):
                    items.append(f"{name}: - {confmerge.label(k)}")
    return items


def _dirty_non_records(repo: Path) -> list[str] | None:
    """Uncommitted tracked or untracked paths in `repo` outside `USER_RECORDS` and `PERSON_CALLBACK_FILES`."""
    p = git(repo, "status", "--porcelain", "-z", "--untracked-files=all")
    if p.returncode != 0:
        return None
    dirty: list[str] = []
    entries = iter(p.stdout.split("\0"))
    for entry in entries:
        if len(entry) <= 3:
            continue
        rel = entry[3:]
        if entry[0] in "RC":
            orig = next(entries, None)
            if orig and not _is_person_data_file(orig):
                dirty.append(orig)
        if not _is_person_data_file(rel):
            dirty.append(rel)
    return sorted(set(dirty))


def auto_restore_person(source: Path, user: Scope, person: Path, *,
                        allow_dirty: bool = True, out=None) -> dict:
    """Apply unapplied person-layer changes from `person` to this user install when safe.

    Never runs in `bot` (personal extensions stay off there). Never overwrites local hand-edits
    in `~/.loome/user/`, hand-written `config/connectors.json`, or conflicting host files; on
    any conflict or validation error everything stays untouched and a needs-user message is returned.
    """
    from . import restore  # noqa: PLC0415 - restore imports sync at module level

    env_name = extensions.environment(user.root).get("env")
    if not env_name or env_name == "bot":
        return {"status": "skipped", "items": [], "needs": [], "notes": []}
    if not user.ledger.is_file():
        return {"status": "skipped", "items": [], "needs": [], "notes": []}
    pending = _unapplied(source, user)
    if not pending:
        return {"status": "skipped", "items": [], "needs": [], "notes": []}
    shown = "; ".join(pending[:4]) + (f"; … {len(pending) - 4} more" if len(pending) > 4 else "")
    cmd = restore_command(user, person)
    if not allow_dirty:
        dirty = _dirty_non_records(person)
        if dirty is None:
            return {"status": "blocked", "items": pending, "notes": [],
                    "needs": [f"{person}: cannot verify git status; auto-restore skipped"]}
        if dirty:
            note = (f"{person} has uncommitted changes ({', '.join(dirty[:3])}"
                    + (" …" if len(dirty) > 3 else "")
                    + f"); auto-restore skipped ({shown}); run `{cmd}` when ready")
            if out is not None:
                print(f"  NOTE    {note}", file=out)
            return {"status": "skipped_dirty", "items": pending, "needs": [], "notes": [note]}
    code, issues, missing = restore.apply_person(user, env_name, person)
    if code in (restore.EXIT_OK, restore.EXIT_MISSING):
        notes = [f"restored person layer from {person} ({shown})"]
        for n in missing:
            notes.append(f"MISSING secret {n} (add it to ~/.loome/secrets.env or a configured store)")
        if out is not None:
            for line in notes:
                print(f"  {line}", file=out)
        return {"status": "restored", "items": pending, "needs": [], "notes": notes}
    detail = "; ".join(issues[:4]) + (f"; … {len(issues) - 4} more" if len(issues) > 4 else "")
    msg = (f"{person} has changes not yet applied on this machine ({shown}); "
           f"auto-restore skipped ({detail}); run `{cmd}`")
    if out is not None:
        for issue in issues[:4]:
            print(f"  CONFLICT {issue}", file=out)
    return {"status": "blocked", "items": pending, "needs": [msg], "notes": []}


def drift(source: Path, user: Scope) -> list[str]:
    """doctor: the host settings and the env repo differ (what sync would write), or the
    env repo has changes not yet applied on this machine (what restore would apply)."""
    env = extensions.environment(user.root)
    repo = env_repo(user)
    if repo is None:
        return []
    out = []
    if env.get("env") == "local":
        from . import confmerge  # noqa: PLC0415
        try:
            _m, files = migrate.build_user(source, repo)
        except Exception:  # noqa: BLE001 - a broken host file is migrate's to report
            files = None
        if files is not None:
            base = migrate.base_dir(repo)
            diff = []
            for name in migrate.USER_FILES:
                if name not in files:
                    continue  # this machine has nothing for it: no information, as in migrate user
                theirs = migrate._load_json(repo / name)
                mine = json.loads(files[name])
                b = migrate._load_json(base / name) if base else None
                if theirs is None and not mine:
                    continue
                plan = confmerge.Plan(theirs or {}, mine, b)
                diff += [f"{name}: {line}" for line in plan.describe()]
            if diff:
                shown = "; ".join(diff[:4]) + (f"; … {len(diff) - 4} more" if len(diff) > 4 else "")
                out.append(f"the host settings and the env repo {repo} differ ({shown}); run "
                           f"`python3 {user.ref}/install/loome.py sync` to capture them")
    pending = _unapplied(source, user)
    if pending:
        shown = "; ".join(pending[:4]) + (f"; … {len(pending) - 4} more" if len(pending) > 4 else "")
        out.append(f"the env repo {repo} has changes not yet applied on this machine ({shown}); "
                   f"run `{restore_command(user, repo)}`")
    return out


def _version_lines(text: str) -> dict[str, dict]:
    out = {}
    for line in text.splitlines():
        if line.startswith("{"):
            try:
                v = json.loads(line)
            except ValueError:
                continue
            if isinstance(v, dict) and v.get("type") == "version" and isinstance(v.get("hash"), str):
                out[v["hash"]] = v
    return out


def _records_message(repo: Path, paths: list[str], own: bool = False) -> tuple[str, str | None]:
    """The central repo's commit message from the staged change: which records are new or updated
    (by their versions), with kind, title, the newest version's branch and time, and its device."""
    new: dict[str, dict] = {}
    old_ids: set[str] = set()
    for rel in paths:
        before = git(repo, "show", f"HEAD:{rel}", own=own)
        after = git(repo, "show", f":{rel}", own=own)
        was = _version_lines(before.stdout if before.returncode == 0 else "")
        old_ids |= {v["id"] for v in was.values()}
        for h, v in _version_lines(after.stdout if after.returncode == 0 else "").items():
            if h not in was:
                cur = new.get(v["id"])
                if cur is None or (v.get("rev", 0), v.get("at", "")) > (cur.get("rev", 0), cur.get("at", "")):
                    new[v["id"]] = v
    if not new:
        return "loome sync: records", None
    kinds: dict[str, int] = {}
    for v in new.values():
        kinds[v.get("kind", "?")] = kinds.get(v.get("kind", "?"), 0) + 1
    n_new = sum(1 for i in new if i not in old_ids)
    subject = f"loome sync: records +{n_new} new ~{len(new) - n_new} updated"
    detail = f"{subject} ({', '.join(f'{k} {n}' for k, n in sorted(kinds.items()))})"
    lines = []
    for ident, v in sorted(new.items(), key=lambda kv: (kv[1].get("kind", ""), kv[0])):
        data = v.get("data") or {}
        legacy = data.get("legacy")
        name = legacy[0] if isinstance(legacy, list) and legacy else ident
        title = " ".join(str(data.get("title") or "").split())
        title = title if len(title) <= 60 else title[:59] + "…"
        where = f"{v['branch']} @ {v.get('at', '?')}" if v.get("branch") else f"@ {v.get('at', '?')}"
        lines.append(f"- {name} {v.get('kind', '?')} {'new' if ident not in old_ids else 'updated'}: "
                     f"{title} ({where}, device {v.get('device', '?')})")
    return (detail if len(detail) <= 72 else subject), "\n".join(lines)


def commit(repo: Path, paths: list[str], message: str, own: bool = False,
           describe=None) -> tuple[bool, str]:
    """Commit exactly these paths (when they changed). (committed, error). `describe(repo, paths)`
    may replace the message by (subject, body) from the staged change."""
    paths = [p for p in paths if (repo / p).exists() or git(repo, "ls-files", "--", p, own=own).stdout.strip()]
    if not paths:
        return False, ""
    a = git(repo, "add", "-A", "--", *paths, own=own)
    if a.returncode != 0:
        return False, a.stderr.strip()[-200:]
    if not git(repo, "diff", "--cached", "--name-only", "--", *paths, own=own).stdout.strip():
        return False, ""
    msgs = ["-m", message]
    if describe is not None:
        subject, body = describe(repo, paths, own)
        msgs = ["-m", subject] + (["-m", body] if body else [])
    c = git(repo, "commit", "-q", *msgs, "--only", "--", *paths, own=own)
    return (c.returncode == 0), ("" if c.returncode == 0 else c.stderr.strip()[-200:])


def _busy(repo: Path) -> bool:
    """A rebase, merge, cherry-pick or revert the user has in progress."""
    for name in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
        p = git(repo, "rev-parse", "--path-format=absolute", "--git-path", name)
        if p.returncode == 0 and Path(p.stdout.strip()).exists():
            return True
    return False


def _upstream_ref(repo: Path) -> tuple[str, str] | None:
    """(remote, branch ref) the current branch tracks, as the user set them."""
    branch = git(repo, "symbolic-ref", "-q", "--short", "HEAD").stdout.strip()
    if not branch:
        return None
    remote = git(repo, "config", "--get", f"branch.{branch}.remote").stdout.strip()
    merge = git(repo, "config", "--get", f"branch.{branch}.merge").stdout.strip()
    return (remote, merge) if remote and merge and remote != "." else None


def _dirty_tracked(repo: Path) -> set[str]:
    """Tracked paths with unstaged or staged modifications relative to HEAD."""
    unstaged = git(repo, "diff", "--name-only", "HEAD").stdout.splitlines()
    staged = git(repo, "diff", "--cached", "--name-only").stdout.splitlines()
    return {line.strip() for line in unstaged + staged if line.strip()}


def pull(repo: Path, *, records_only: bool = False, pull_only: bool = False,
         central: bool = False) -> str | None:
    """Rebase onto the upstream when there is one; None when fine, else why not."""
    # Check _busy before upstream(): a real rebase detaches HEAD so @{u} is empty.
    if _busy(repo):
        return "has a rebase or merge in progress; not pulled"
    if not upstream(repo):
        return None
    already_fetched = False
    dirty = _dirty_tracked(repo)
    if dirty:
        if not records_only:
            return "has uncommitted changes; not pulled"
        # In push-capable records-only mode, commit a dirty records file first; in pull-only mode
        # never create a commit and treat all dirty tracked files as protected WIP.
        own = sorted(p for p in dirty if _is_records_file(p, central))
        if not pull_only and own:
            _ok, err = commit(repo, own, "loome sync: records",
                              describe=_records_message if central else None)
            if err:
                return f"cannot commit local {', '.join(own)} before pull: {err}"
            dirty = _dirty_tracked(repo)
        other_dirty = dirty if pull_only else (dirty - set(own))
        if other_dirty:
            ref = _upstream_ref(repo)
            if not ref:
                return None
            remote, _merge = ref
            fetched = git(repo, "fetch", "-q", remote)
            if fetched.returncode != 0:
                return f"fetch failed ({fetched.stderr.strip()[-160:]}); left as it was"
            behind = git(repo, "rev-list", "--count", "HEAD..@{u}").stdout.strip()
            if behind in ("", "0"):
                return None
            changed = {line.strip() for line in git(repo, "diff", "--name-only", "HEAD..@{u}").stdout.splitlines()
                       if line.strip()}
            overlap = sorted(other_dirty & changed)
            if overlap:
                return (f"has uncommitted changes overlapping upstream ({', '.join(overlap[:3])}); "
                        "not pulled")
            already_fetched = True
    # Rebase directly onto the already-fetched @{u} when using --autostash so no second fetch
    # can introduce an unscreened overlap with dirty user files (avoids TOCTOU).
    if already_fetched:
        p = git(repo, "rebase", "-q", "--autostash", "@{u}")
    else:
        p = git(repo, "pull", "-q", "--rebase")
    if p.returncode != 0:
        while _busy(repo):
            unmerged = [line.strip() for line in
                        git(repo, "diff", "--name-only", "--diff-filter=U").stdout.splitlines()
                        if line.strip()]
            if not unmerged or not all(rel == PROJECT_RECORDS or _is_records_file(rel, central) for rel in unmerged):
                git(repo, "rebase", "--abort")  # not a records-only merge-driver stop
                break
            cb_unmerged = [rel for rel in unmerged if rel in PERSON_CALLBACK_FILES]
            rec_unmerged = [rel for rel in unmerged if rel not in PERSON_CALLBACK_FILES]
            if not all(_records_export_ok(repo / rel) for rel in rec_unmerged):
                git(repo, "rebase", "--abort")
                break
            if any(not _merge_callback_conflict(repo, rel) for rel in cb_unmerged):
                git(repo, "rebase", "--abort")
                break
            add = git(repo, "add", "--", *unmerged)
            if add.returncode != 0:
                git(repo, "rebase", "--abort")
                break
            if not git(repo, "diff", "--cached", "--name-only").stdout.strip():
                cont = git(repo, "rebase", "--skip")
            else:
                # GIT_EDITOR in the environment overrides -c core.editor, so set both to avoid any prompt.
                cont = git(repo, "-c", "core.editor=true", "rebase", "--continue",
                           extra_env={"GIT_EDITOR": "true"})
            if cont.returncode == 0:
                return None
            p = cont
        return f"pull failed ({p.stderr.strip()[-160:]}); left as it was"
    return None


def push(repo: Path, *, records_only: bool = False, central: bool = False) -> tuple[bool, str]:
    """Push the branch to the upstream the user set (never forced, never another remote or
    branch: push.default and pushRemote do not apply). (pushed, note)."""
    up, ref = upstream(repo), _upstream_ref(repo)
    if not up or not ref:
        return False, "no upstream: nothing pushed (set one with `git push -u <remote> <branch>`)"
    ahead = git(repo, "rev-list", "--count", "@{u}..HEAD").stdout.strip()
    if ahead in ("", "0"):
        return False, f"in step with {up}"
    remote, merge = ref
    p = git(repo, "push", "-q", remote, f"HEAD:{merge}")
    if p.returncode != 0:
        kw = {"central": True} if central else {}
        why = pull(repo, records_only=True, **kw) if records_only else pull(repo, **kw)
        if why is None and any(_conflict_count(repo / rel)
                               for rel in (USER_RECORDS, PROJECT_RECORDS,
                                           *(central_files(repo) if central else ()))):
            return False, f"push to {up} paused: remote record conflict(s) pulled"
        if why is None:
            p = git(repo, "push", "-q", remote, f"HEAD:{merge}")
        else:
            return False, f"push to {up} failed: {why}"
    if p.returncode != 0:
        return False, f"push to {up} failed: {p.stderr.strip()[-160:]}"
    return True, f"pushed {ahead} commit(s) to {up}"


def _whole_index(repo: Path) -> bool:
    """In a pre-commit hook: the commit takes the repo's own index (`git commit`, `-a`), not a
    temporary one (`git commit -- <paths>`), so a file staged here stays staged afterwards."""
    idx = os.environ.get("GIT_INDEX_FILE")
    return not idx or Path(idx).name in ("index", "index.lock")


# --- hooks ---------------------------------------------------------------------------------


def hook_text(event: str) -> str:
    return (f"#!/bin/sh\n{HOOK_MARK} (written by loome restore; remove this file to turn it off,\n"
            "# or set \"sync\": {\"auto\": false} in ~/.loome/config/loome.json)\n"
            f"[ -n \"${ACTIVE}\" ] && exit 0\n"
            "f=\"$HOME/.loome/install/loome.py\"; [ -f \"$f\" ] || exit 0\n"
            f"python3 \"$f\" sync --hook {event} --repo \"$(git rev-parse --show-toplevel)\"\n"
            f"[ $? -eq {EXIT_GUARD} ] && exit 1  # the branch guard (records live on the central branch only)\n"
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


def remove_hooks(repo: Path) -> list[str]:
    """Remove loome's sync hooks from the repo's common hooks directory. Returns removed names."""
    p = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if p.returncode != 0 or not p.stdout.strip():
        raise LoomeError(f"{repo}: cannot locate git hooks directory to remove loome sync hooks")
    hooks = Path(p.stdout.strip()) / "hooks"
    removed = []
    for event in HOOKS:
        path = hooks / event
        if path.is_file() and HOOK_MARK in path.read_text(encoding="utf-8", errors="replace"):
            path.unlink()
            removed.append(event)
    return removed


def remove_merge_driver(source: Path, repo: Path) -> bool:
    """Remove loome's clone-local data merge driver from repo."""
    script = source / "core" / "store" / "loome_data.py"
    if not script.is_file():
        raise LoomeError(f"cannot remove data merge driver from {repo}: {script} not found")
    p = subprocess.run([sys.executable, "-B", str(script), "setup-merge", "--remove", "--repo", str(repo)],
                       capture_output=True, text=True, env=_clean_env(), stdin=subprocess.DEVNULL)
    if p.returncode != 0:
        msg = (p.stderr or p.stdout).strip()[-200:]
        raise LoomeError(f"cannot remove data merge driver from {repo}: {msg or f'exit {p.returncode}'}")
    try:
        payload = json.loads(p.stdout)
    except ValueError as exc:
        raise LoomeError(f"cannot remove data merge driver from {repo}: invalid output ({exc})") from None
    if not isinstance(payload, dict) or not payload.get("ok"):
        raise LoomeError(f"cannot remove data merge driver from {repo}: {payload}")
    return bool((payload.get("data") or {}).get("removed"))


def legacy_records(user: Scope) -> list[str]:
    """doctor: with a central repo, a project repo's own records file is superseded."""
    central = central_repo(user)
    if central is None:
        return []
    return [_superseded(repo / PROJECT_RECORDS, central)
            for repo in project_repos(user) if (repo / PROJECT_RECORDS).is_file()]


def _restored_clones(user: Scope) -> list[Path]:
    try:
        clones = json.loads((user.local / "restored-clones.json").read_text(encoding="utf-8"))["clones"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    return [Path(c) for c in clones if (Path(c) / ".git").exists()]


def central_coverage(user: Scope) -> list[str]:
    """doctor: a restored project repo whose default branch moved its config to the central place
    while this install's central place is another project's (or none)."""
    central = central_repo(user)
    out = []
    for repo in _restored_clones(user):
        if central is not None and _common_dir(central) == _common_dir(repo):
            continue
        slugs = projectcfg.remote_config_slugs(repo)
        if slugs:
            out.append(f"{repo}: its default branch holds the project config in "
                       f"{CENTRAL_DIRNAME}/{slugs[0]}/config/, but this install's central place is "
                       f"{central or 'not set'}: its config is not read here; run "
                       f"`loome sync --central-from {repo}`")
    return out


def central_missing(user: Scope) -> list[str]:
    """doctor: the central worktree recorded in the environment is gone, so no project config is
    read on this machine until it is recreated."""
    gone = projectcfg.missing_central(user.root)
    if gone is None:
        return []
    return [f"the recorded central config worktree {gone} is missing (no .git): project config is not "
            "read here; recreate it with `loome sync --central-from <project repo>`"]


def config_schedules(user: Scope) -> list[str]:
    """doctor: a cron entry or LaunchAgent that passes `--config <repo>/.loome/config/project.json`
    for a project whose config moved to the central place."""
    moved = []
    for repo in _restored_clones(user):
        found = projectcfg.project_config(repo, user.root, mapped=False)
        if (found and found.central) or projectcfg.remote_config_slugs(repo):
            moved.append(repo)
    if not moved:
        return []
    texts: list[tuple[str, str]] = []
    try:
        p = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=5,
                           stdin=subprocess.DEVNULL)
        if p.returncode == 0:
            texts.append(("crontab", p.stdout))
    except (OSError, subprocess.SubprocessError):
        pass
    agents = user.host / "Library" / "LaunchAgents"
    try:
        for f in sorted(agents.glob("*.plist")):
            texts.append((str(f), f.read_text(encoding="utf-8", errors="ignore")))
    except OSError:
        pass
    out = []
    for repo in moved:
        legacy = f"{repo}/{LOOME_DIRNAME}/{CONFIG_NAME}/project.json"
        for where, text in texts:
            if legacy in text:
                out.append(f"{where} passes --config {legacy}, but this project's config moved to the "
                           f"central place; run the command from the checkout without --config")
    return out


def legacy_config(user: Scope, extra: Path | None = None) -> list[str]:
    """doctor: a checkout that still carries `.loome/config/` while the project's config is in the
    central place; the central one is read and the copy is stale."""
    out = []
    for repo in [*project_repos(user), *([extra] if extra else [])]:
        found = projectcfg.project_config(repo, user.root, mapped=False)
        if found and found.central and (repo / LOOME_DIRNAME / CONFIG_NAME).is_dir() \
                and repo.resolve() != found.config_dir.parents[3].resolve():
            msg = (f"{repo}/.loome/config/ is a stale copy: the project's config is read from "
                   f"{found.config_dir} (central); delete it with git, and change shared config only "
                   "with `loome config commit`")
            if msg not in out:
                out.append(msg)
    return out


def _common_dir(repo: Path) -> Path | None:
    p = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(p.stdout.strip()).resolve() if p.returncode == 0 and p.stdout.strip() else None


def _record_paths(paths) -> list[str]:
    """Record files only (not other future per-project files under .loome/projects/)."""
    return sorted(p for p in paths if p == PROJECT_RECORDS or _is_central_records(p))


def _config_guard(user: Scope, repo: Path, central: Path) -> list[str] | None:
    """A commit that adds or changes `.loome/config/**` in a checkout of a project whose config lives
    in the central place: the central config is the only current one, so the copy is refused.
    Deleting the legacy copy is fine."""
    place = projectcfg.central_place(user.root)
    if place is None or place[0].resolve() != central.resolve():
        return None
    changed = git(repo, "diff", "--cached", "--name-only", "--diff-filter=ACMRT", "--", ".loome/config",
                  own=True).stdout.splitlines()
    if not changed:
        return None
    rel = f"{CENTRAL_DIRNAME}/{place[1]}/config"
    lines = [f"loome: commit refused. This project's config lives in the central place ({central}, "
             f"{rel}/), so a change to .loome/config/ here would never be read:"]
    lines += [f"  {p}" for p in changed]
    lines += ["Unstage it (git restore --staged -- .loome/config) and change the shared config with",
              f"  python3 ~/.loome/install/loome.py config commit {' '.join(shlex.quote(p) for p in changed)}",
              "which commits it straight to the central default branch."]
    return lines


def branch_guard(user: Scope, repo: Path) -> tuple[list[str] | None, str | None]:
    """Pre-commit: in any other checkout or worktree of a repo that has a central worktree, a commit
    must not change record files (they live on the central branch only), except to a version the
    central branch has (or had), which is what restoring from it or merging it produces; deleting
    the legacy file is fine. (refusal text or None, a NOTE or None)."""
    central = central_repo(user)
    if central is None or repo.resolve() == central.resolve():
        return None, None
    common = _common_dir(central)
    if common is None or common != _common_dir(repo):
        return None, None
    cfg_refusal = _config_guard(user, repo, central)
    if cfg_refusal:
        return cfg_refusal, None
    staged = _record_paths(git(repo, "diff", "--cached", "--name-only", own=True).stdout.splitlines())
    if not staged:
        return None, None
    up = upstream(central)
    if not up:
        return None, (f"NOTE    the central worktree {central} has no readable upstream (a rebase in "
                      "progress, or none set); the branch guard is skipped")

    def blob(ref: str) -> str | None:
        p = git(repo, "rev-parse", "-q", "--verify", ref, own=True)
        return p.stdout.strip() if p.returncode == 0 else None

    def history(path: str) -> set[str]:
        raw = git(repo, "log", "--format=", "--raw", "--no-abbrev", "--full-history", up, "--", path).stdout
        return {line.split()[3] for line in raw.splitlines() if line.startswith(":") and len(line.split()) > 3}

    merge_head = blob("MERGE_HEAD")
    from_main = bool(merge_head) and git(repo, "merge-base", "--is-ancestor", merge_head, up).returncode == 0
    changed = []
    for p in staged:
        b = blob(f":{p}")
        if b is None and p == PROJECT_RECORDS:
            continue
        if b == blob(f"{up}:{p}") or (b and b in history(p)) or (from_main and b == blob(f"MERGE_HEAD:{p}")):
            continue
        changed.append(p)
    if not changed:
        return None, None
    present = [p for p in changed if blob(f"{up}:{p}")]
    absent = [p for p in changed if p not in present]
    quoted = " ".join(shlex.quote(p) for p in present)
    lines = [f"loome: commit refused. It changes record files, which live only on {up} "
             f"(central worktree {central}):"]
    lines += [f"  {p}" for p in changed]
    lines += ["Fix it in three steps:",
              f"  1. python3 ~/.loome/install/loome.py sync --settle-branch --repo {shlex.quote(str(repo.resolve()))}",
              "     (merges this checkout's records into the store and the central branch, and does step 2)",
              "     by hand: `python3 ~/.loome/install/loome.py sync` after merging each file above with "
              "`python3 ~/.loome/core/store/loome_data.py merge <file>`"]
    if present:
        lines.append(f"  2. git checkout {up} -- {quoted}")
    if absent:
        lines.append(f"  2. git rm --cached -- {' '.join(shlex.quote(p) for p in absent)}   "
                     f"(absent on {up}; delete the file too)")
    lines.append("  3. commit again")
    return lines, None


def move_config(user: Scope, out) -> bool:
    """`--move-config`: in the central worktree, move `.loome/config` to `.loome/projects/<slug>/config`
    with git and commit it; the normal sync pushes it. Idempotent. Returns whether it committed."""
    central = central_repo(user)
    if central is None:
        raise LoomeError("--move-config: no central repo is set (see `sync --central-from`)")
    slug = extensions.environment(user.root).get("central_slug") or project_slug(central)
    if not _safe_slug(slug):
        raise LoomeError(f"--move-config: project slug {slug!r} is not a usable directory name")
    dest = f"{CENTRAL_DIRNAME}/{slug}/config"
    if (central / dest).is_dir():
        print(f"central config {central / dest}: already there", file=out)
        if (central / LOOME_DIRNAME / CONFIG_NAME).is_dir():
            print(f"NOTE    {central}/.loome/config/ is still there too; the central config wins "
                  "(remove the old copy with git)", file=out)
        record_central(user, central, slug)
        return False
    if not (central / LOOME_DIRNAME / CONFIG_NAME).is_dir():
        raise LoomeError(f"--move-config: {central} has no .loome/config/ to move")
    if _busy(central):
        raise LoomeError(f"--move-config: a rebase or merge is in progress in {central}")
    dirty = git(central, "status", "--porcelain", "--ignored", "--untracked-files=all", "--",
                f"{LOOME_DIRNAME}/{CONFIG_NAME}").stdout.strip()
    if dirty:
        raise LoomeError(f"--move-config: {central}/.loome/config has uncommitted, untracked or ignored "
                         f"files; commit or remove them first:\n{dirty[:400]}")
    up = upstream(central)
    if up:
        git(central, "fetch", "-q", up.split("/", 1)[0])
        if git(central, "merge", "--ff-only", "-q", up).returncode != 0:
            raise LoomeError(f"--move-config: {central} cannot fast-forward to {up}; sync first")
    (central / dest).parent.mkdir(parents=True, exist_ok=True)
    m = git(central, "mv", f"{LOOME_DIRNAME}/{CONFIG_NAME}", dest)
    if m.returncode != 0:
        raise LoomeError(f"--move-config: git mv failed: {m.stderr.strip()[-300:]}")
    c = git(central, "commit", "-q", "-m", f"chore(loome): project config moved to {dest} (central)",
            "--only", "--", f"{LOOME_DIRNAME}/{CONFIG_NAME}", dest)
    if c.returncode != 0:
        raise LoomeError(f"--move-config: commit failed: {c.stderr.strip()[-300:]}")
    record_central(user, central, slug)
    print(f"central config: .loome/config -> {dest} committed in {central}; sync pushes it", file=out)
    return True


def settle_branch(source: Path, user: Scope, repo: Path | None, no_push: bool, merge, out) -> int:
    """Steps 1 and 2 of the branch guard for this checkout (no commit): its record files are merged
    into the store, everything is synced to the central branch, then the files are restored from it."""
    central = central_repo(user)
    if central is None:
        raise LoomeError("--settle-branch: no central repo is set (see `sync --central-from`)")
    top = git(repo or Path.cwd(), "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        raise LoomeError(f"--settle-branch: {repo or Path.cwd()} is not in a git checkout")
    top = Path(top.stdout.strip())
    if top.resolve() == central.resolve():
        raise LoomeError("--settle-branch: this is the central worktree itself")
    files = [r for r in [PROJECT_RECORDS, *central_files(top)] if (top / r).is_file()]
    for rel in files:
        slug = rel.split("/")[2] if rel != PROJECT_RECORDS else None
        _ch, notes, errors = _records_core(user, top, "project", slug=slug, export=False, rel=rel,
                                           pattern=CENTRAL_PATTERN if slug else None)
        for n in notes:
            print(f"  records {n}", file=out)
        if errors:
            for e in errors:
                print(f"PROBLEM {e}", file=out)
            return EXIT_PROBLEM
    code = run(source, user, None, None, no_push, merge, out)
    up = upstream(central)
    ahead = git(central, "rev-list", "--count", "@{u}..HEAD").stdout.strip() if up else None
    if code != EXIT_OK or no_push or not up or ahead != "0":
        why = ("the sync reported problems or items for you above" if code != EXIT_OK
               else "--no-push was given" if no_push else "the central branch has no upstream" if not up
               else f"the central branch has {ahead} commit(s) not pushed")
        print(f"PROBLEM files not restored: {why}; settle that, then rerun --settle-branch", file=out)
        return code if code != EXIT_OK else EXIT_PROBLEM
    for rel in files:
        if git(top, "cat-file", "-e", f"{up}:{rel}").returncode == 0:
            r = git(top, "checkout", up, "--", rel)
            print(f"  {rel}: restored from {up}" if r.returncode == 0 else f"PROBLEM {rel}: {r.stderr.strip()[-160:]}",
                  file=out)
        elif git(top, "ls-files", "--", rel).stdout.strip():
            git(top, "rm", "-q", "--cached", "--", rel)
            print(f"  {rel}: not on {up}; unstaged (delete the file if it is not needed)", file=out)
    return code


def hook_problems(user: Scope) -> list[str]:
    if not settings(user.root)["auto"]:
        return []
    out = []
    recorded = extensions.environment(user.root).get("central_dir")
    if recorded and central_repo(user) is None and extensions.environment(user.root).get("env") != "bot":
        out.append(f"the central repo {recorded} is recorded but is not a git checkout; sync skips it "
                   "(check it out there again, or restore with --central <checkout>)")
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


def records_sync(user: Scope, *, pull_only: bool = False, no_push: bool = False,
                 restore_person: bool = False, out=None) -> dict:
    """Sync only the records files: the user part (`records.loome.jsonl`) in the env repo and, when
    a central repo is set, each project's part (`projects/<slug>/records.loome.jsonl`) there.

    Safe across local, cloud, and bot environments: never captures host settings, never touches
    project repos, and never commits other files in the env repo or the central repo.
    Only the stop hook requests a user-level refresh after a clean pull.
    """
    cfg = settings(user.root)
    env_name = extensions.environment(user.root).get("env")
    person = env_repo(user)
    # A bot run points at the owner's checkout: it leaves the central repo alone, like the user part.
    central = None if env_name == "bot" else central_repo(user)
    notes: list[str] = []
    problems: list[str] = []
    needs: list[str] = []
    res = {
        "exit_code": EXIT_OK,
        "skipped": None,
        "pulled": False,
        "pushed": False,
        "changed": False,
        "restored": False,
        "conflicts": 0,
        "race_conflict": False,
        "notes": notes,
        "problems": problems,
        "needs": needs,
    }
    if person is None and central is None:
        res["skipped"] = "no_env_repo"
        return res

    def say(text: str) -> None:
        if out is not None:
            print(f"  {text}", file=out)

    if central is None and out is not None and extensions.environment(user.root).get("env") == "bot":
        configured = extensions.environment(user.root).get("central_dir")
        if configured:
            say(f"NOTE    {BOT_CENTRAL_NOTE.format(configured)}")

    def finish() -> dict:
        if out is not None:
            for p in problems:
                print(f"PROBLEM {p}", file=out)
            for n in needs:
                print(f"NEEDS YOU {n}", file=out)
        res["exit_code"] = EXIT_PROBLEM if problems else (EXIT_NEEDS_USER if needs else EXIT_OK)
        return res

    def ok_state(**fields) -> None:
        """Record a success in the sync state, unless an earlier repo's pass of this run failed:
        its last_error and times must stand."""
        if not problems:
            write_records_sync_state(user, last_error=None, **fields)

    def pull_and_merge(repo: Path, label: str, pattern: str, core, conflicts, kw=None) -> bool:
        """Phase A of one repo's records-only pass: setup-merge, pull, and merge into store."""
        has_up = bool(upstream(repo))
        do_pull = pull_only or not no_push

        # Register the merge driver BEFORE pulling so fresh hosts (including bot) never hit
        # git's line-based 3-way merge on their first diverged pull.
        if not _busy(repo):
            sm_code, sm_res = _store(user, "setup-merge", "--repo", str(repo), "--pattern", pattern)
            if sm_code != 0 or not sm_res.get("ok"):
                msg = f"{repo}: cannot register merge driver ({(sm_res.get('error') or {}).get('message')})"
                problems.append(msg)
                write_records_sync_state(user, last_error=msg)
                return False

        pulled_ok = False
        if do_pull and has_up:
            why = pull(repo, records_only=True, pull_only=pull_only, **(kw or {}))
            if why:
                problems.append(f"{repo}: {why}")
                write_records_sync_state(user, last_error=why)
                return False
            pulled_ok = True

        if _busy(repo):
            msg = f"{repo}: has a rebase or merge in progress; skipped"
            problems.append(msg)
            write_records_sync_state(user, last_error=msg)
            return False

        _ch, rec_notes, rec_errors = core(merge=True, export=False)
        notes.extend(rec_notes)
        for note in rec_notes:
            say(f"records {note}")
        if rec_errors:
            problems.extend(rec_errors)
            write_records_sync_state(user, last_error="; ".join(rec_errors))
            return False

        if pulled_ok:
            res["pulled"] = True
            ok_state(last_pull_at=time.time())

        if pull_only:
            n_conflicts = conflicts()
            if store_exists(user):
                code, c_res = _store(user, "conflicts")
                if code == 0 and c_res.get("ok") and isinstance(c_res.get("data"), list):
                    n_conflicts = max(n_conflicts, len(c_res["data"]))
            res["conflicts"] += n_conflicts
            if n_conflicts:
                needs.append(f"{repo}: {n_conflicts} record(s) have unresolved merge conflicts; "
                             "settle them with `loome data conflicts` and `loome data resolve`")
        return True

    def export_and_push(repo: Path, label: str, core, files, conflicts, kw=None) -> None:
        """Phase B of one repo's records-only pass: export, commit, and push."""
        changed, rec_notes, rec_errors = core(merge=False, export=True)
        notes.extend(rec_notes)
        res["changed"] = res["changed"] or changed
        for note in rec_notes:
            say(f"records {note}")
        if changed:
            say(f"records: {repo / label} updated")
        if rec_errors:
            problems.extend(rec_errors)
            write_records_sync_state(user, last_error="; ".join(rec_errors))
            return

        n_conflicts = conflicts()
        res["conflicts"] += n_conflicts
        if n_conflicts:
            needs.append(f"{repo}: {n_conflicts} record(s) have unresolved merge conflicts; "
                         "settle them with `loome data conflicts` and `loome data resolve`")

        ok_c, err = commit(repo, files(), "loome sync: records", describe=_records_message if kw else None)
        if err:
            problems.append(f"{repo}: commit failed: {err}")
            write_records_sync_state(user, last_error=err)
            return
        if ok_c:
            say(f"committed {label} in {repo}")

        if not no_push and cfg["push"]:
            if n_conflicts:
                say(f"{repo}: not pushed (resolve record conflicts first)")
            else:
                head_before_push = git(repo, "rev-parse", "HEAD").stdout.strip()
                done, note = push(repo, records_only=True, **(kw or {}))
                say(f"{'pushed ' if done else ''}{repo}: {note}")
                if done:
                    res["pushed"] = True
                    # If push() rebased onto new remote commits before succeeding, merge those into DB.
                    if git(repo, "rev-parse", "HEAD").stdout.strip() != head_before_push:
                        _ch, extra_notes, extra_errors = core(merge=True, export=False)
                        notes.extend(extra_notes)
                        if extra_errors:
                            problems.extend(extra_errors)
                            write_records_sync_state(user, last_error="; ".join(extra_errors))
                            return
                    now_ts = time.time()
                    ok_state(last_pull_at=now_ts, last_push_at=now_ts)
                elif note.startswith("push to "):
                    if conflicts():
                        res["race_conflict"] = True
                        _ch, c_notes, c_errors = core(merge=True, export=True)
                        notes.extend(c_notes)
                        problems.extend(c_errors)
                        res["conflicts"] += conflicts()
                        _ok, c_err = commit(repo, files(), "loome sync: records",
                                            describe=_records_message if kw else None)
                        if c_err:
                            problems.append(f"{repo}: commit failed: {c_err}")
                        needs.append(f"{repo}: record(s) changed on both sides; settle them with "
                                     "`loome data conflicts` and `loome data resolve`")
                    else:
                        problems.append(f"{repo}: {note}")
                        write_records_sync_state(user, last_error=note)
                elif note.startswith("in step with"):
                    now_ts = time.time()
                    ok_state(last_pull_at=now_ts, last_push_at=now_ts)

    with sync_lock(user):
        if out is not None:
            mode = "pull-only" if pull_only else ("no push" if (no_push or not cfg["push"]) else "push")
            print(f"loome sync: records-only ({mode})", file=out)
        # Merge every available repo into the local store before exporting any of them, so a
        # work_item that flipped visibility (private <-> shared) on another machine converges
        # cleanly without a spurious re-export to its old repo.
        ready: list[tuple] = []
        if person is not None:
            def _person_core(*, merge: bool = True, export: bool = True) -> tuple[bool, list[str], list[str]]:
                ch, n, e = _records_core(user, person, "user", export=export, merge=merge)
                cb_ch, cb_n, cb_e = _sync_person_callbacks(
                    user, person, export=export,
                    pull=(not export and (pull_only or not no_push)),
                    push=(export and not pull_only and not no_push and cfg["push"]),
                ) if (merge or export) else (False, [], [])
                return (ch or cb_ch), (n + cb_n), (e + cb_e)

            def _person_files() -> list[str]:
                return [USER_RECORDS, *PERSON_CALLBACK_FILES]

            p_conflicts = lambda: _conflict_count(person / USER_RECORDS)  # noqa: E731
            if pull_and_merge(person, USER_RECORDS, USER_RECORDS, _person_core, p_conflicts):
                ready.append(("person", person, USER_RECORDS, _person_core, _person_files, p_conflicts, None))
        if central is not None:
            c_core = lambda *, merge=True, export=True: _central_core(user, central, export=export, merge=merge)  # noqa: E731
            c_files = lambda: central_files(central)  # noqa: E731
            c_conflicts = lambda: _central_conflicts(central)  # noqa: E731
            if pull_and_merge(central, CENTRAL_PATTERN, CENTRAL_PATTERN, c_core, c_conflicts, kw={"central": True}):
                ready.append(("central", central, CENTRAL_PATTERN, c_core, c_files, c_conflicts, {"central": True}))
        if not pull_only:
            for kind_tag, repo, label, core, files, conflicts, kw in ready:
                export_and_push(repo, label, core, files, conflicts, kw=kw)
                if kind_tag == "person" and restore_person and res["pulled"] and not problems and not needs:
                    ar = auto_restore_person(user.root, user, person, allow_dirty=False, out=out)
                    if ar["status"] == "restored":
                        res["restored"] = True
                    notes.extend(ar["notes"])
                    needs.extend(ar["needs"])

    return finish()


def _read_pending_at(pending_path: Path, default: float) -> float:
    try:
        return float(json.loads(pending_path.read_text(encoding="utf-8")).get("pending_at", default))
    except (OSError, ValueError, TypeError):
        return default


def debounced_records_sync(user: Scope, delay: float, *, no_push: bool = False,
                           restore_person: bool = False, out=None) -> dict:
    """Coalesce rapid writes into one records-only sync using a non-blocking debounce lock.

    Re-checks `pending_at` after each sync pass while still holding the lock so writes that
    arrive during an in-flight push are never lost.
    """
    state_root = resolve_state_root(user)[0]
    # Intake workers cannot apply configuration. Coalesce like requests separately,
    # then serialize all actual Git and restore operations through sync_lock.
    lock_path = state_root / ("sync-restore-debounce.lock" if restore_person else DEBOUNCE_LOCK_NAME)
    pending_path = state_root / PENDING_STATE_NAME
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if fcntl is None:  # pragma: no cover - non-POSIX fallback
        if delay > 0:
            time.sleep(delay)
        return records_sync(user, no_push=no_push, restore_person=restore_person, out=out)
    with open(lock_path, "a+", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"exit_code": EXIT_OK, "skipped": "debouncer_active", "pulled": False,
                    "pushed": False, "changed": False, "restored": False, "conflicts": 0,
                    "race_conflict": False, "notes": [], "problems": [], "needs": []}
        try:
            max_passes = 5
            res = None
            for _ in range(max_passes):
                start = time.time()
                deadline = start + max(delay * 5.0, 15.0)
                while delay > 0:
                    pending_at = _read_pending_at(pending_path, start)
                    target = min(pending_at + delay, deadline)
                    remaining = target - time.time()
                    if remaining <= 0:
                        break
                    time.sleep(min(0.2, remaining))
                synced_pending_at = _read_pending_at(pending_path, start)
                res = records_sync(user, no_push=no_push, restore_person=restore_person, out=out)
                if res["exit_code"] != EXIT_OK:
                    break
                if _read_pending_at(pending_path, synced_pending_at) <= synced_pending_at:
                    break
            return res
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def run(source: Path, user: Scope, repo: Path | None, hook: str | None, no_push: bool,
        merge, out) -> int:
    cfg = settings(user.root)
    if hook and (not cfg["auto"] or os.environ.get(ACTIVE)):
        return EXIT_OK
    try:
        with sync_lock(user):
            return _run_locked(source, user, repo, hook, no_push, merge, out, cfg=cfg)
    except OSError as exc:
        if hook and (isinstance(exc, PermissionError) or exc.errno == errno.EROFS):
            return _run_locked(source, user, repo, hook, no_push, merge, out,
                               cfg=cfg, lock_blocked=str(resolve_state_root(user)[0]))
        raise


def _run_locked(source: Path, user: Scope, repo: Path | None, hook: str | None, no_push: bool,
                merge, out, *, cfg: dict | None = None, lock_blocked: str | None = None) -> int:
    cfg = cfg if cfg is not None else settings(user.root)
    if hook and (not cfg["auto"] or os.environ.get(ACTIVE)):
        return EXIT_OK
    central_wt = central_repo(user)
    if hook and repo is not None and central_wt is not None and repo.resolve() == central_wt.resolve():
        return EXIT_OK  # a commit made in the central worktree itself: loome's own commits set ACTIVE
    if hook == "pre-commit" and repo is not None:
        refusal, note = branch_guard(user, repo)
        if note:
            print(note, file=out)
        if refusal:
            print("\n".join(refusal), file=out)
            return EXIT_GUARD
    env = extensions.environment(user.root)
    env_name = env.get("env")
    person = env_repo(user)
    central = central_repo(user)
    # A bot run leaves the central repo alone (like the user part), but project repos still hold no
    # records of their own once one is set.
    central_sync = None if env_name == "bot" else central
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
    # With a central repo the project repos hold no loome records: they are not pulled, staged,
    # committed or pushed; a legacy records file in one is only merged into the store.
    legacy = projects if central is not None else []
    if central is not None:
        projects = []
    pulling = not no_push and hook != "pre-commit"
    pushing = pulling and cfg["push"]
    needs, problems = [], []
    # Records with a user part go to the env repo, except in a bot run (the owner's repo).
    person_records = person is not None and env_name != "bot"
    synced = ([person] if person_records else []) + ([central_sync] if central_sync is not None else [])
    if hook:
        # A hook cannot write its targets or lock (a host sandbox around the commit): defer, never fail.
        blocked_paths = [b for b in (_unwritable(r) for r in synced) if b] or (
            [lock_blocked] if lock_blocked else []
        )
        if blocked_paths:
            _mark_deferred(user, hook, repo, blocked_paths)
            print(f"loome sync: deferred ({hook}; cannot write {blocked_paths[0]} here); "
                  f"`{CATCH_UP}` catches up", file=out)
            return EXIT_OK

    def say(text: str) -> None:
        print(f"  {text}", file=out)

    print(f"loome sync: environment {env_name or 'none'}"
          + (f", hook {hook}" if hook else "") + ("" if pushing else ", no push"), file=out)
    if central is not None and env_name == "bot":
        say(f"NOTE    {BOT_CENTRAL_NOTE.format(central)}")

    # 1. pull
    pulled_failed: set[Path] = set()
    if pulling:
        for r in synced + ([] if hook else projects):
            why = pull(r, records_only=True, central=True) if r == central_sync else pull(r)
            if why:
                say(f"PROBLEM {r}: {why}")
                problems.append(f"{r}: {why}")
                pulled_failed.add(r)
            elif r == person and upstream(r):
                write_records_sync_state(user, last_pull_at=time.time(), last_error=None)

    # Never mutate or commit to repos whose pull failed or that have a merge/rebase in progress.
    blocked = set(pulled_failed)
    for r in synced + ([] if hook == "pre-push" else projects):
        if r not in blocked and _busy(r):
            blocked.add(r)
            if hook == "pre-commit":
                msg = (f"merge or rebase in progress; {PROJECT_RECORDS} goes into the next commit"
                       if r not in (person, central_sync) else "has a rebase or merge in progress; skipped")
                say(f"NOTE    {r}: {msg}")
            else:
                say(f"PROBLEM {r}: has a rebase or merge in progress; skipped")
                problems.append(f"{r}: has a rebase or merge in progress; not synced")

    # 2. capture
    capture_ok = True
    if person is not None and env_name == "local" and person not in blocked:
        code, lines = capture(source, person, merge, out)
        for line in lines:
            say(("" if line.startswith("CONFLICT") else "settings ") + line)
        if code == migrate.EXIT_CONFLICT:
            capture_ok = False
            needs.append(f"host settings not captured into {person}: settle the conflicts above "
                         "with --strategy mine|theirs|merge (or run sync at a terminal)")
        elif code != migrate.EXIT_OK:
            capture_ok = False
            problems.append(f"capture into {person} exited {code}")
    if person is not None and person not in blocked:
        if pulling and not hook and capture_ok and person_records:
            ar = auto_restore_person(source, user, person, allow_dirty=True, out=out)
            needs.extend(ar["needs"])
        else:
            pending = _unapplied(source, user)
            if pending:
                shown = "; ".join(pending[:4]) + (f"; … {len(pending) - 4} more" if len(pending) > 4 else "")
                say(f"NOTE    {person} has changes not yet applied on this machine ({shown}); "
                    f"run `{restore_command(user, person)}`")

    # 3. records (the pre-push hook exports the env repo's user part and the central repo's parts
    # before pushing them; the project repos' own parts are written by the other runs)
    targets = ([(person, "user")] if person_records else []) + \
        ([(central_sync, "central")] if central_sync is not None else []) + \
        ([] if hook == "pre-push" else [(p, "project") for p in projects])
    # A legacy project file is merged first, so the central export below carries it.
    for r in ([] if hook == "pre-push" else legacy):
        notes, errors = _legacy_project_records(user, r, central)
        for note in notes + errors:
            say(f"records {note}")
        if (r / PROJECT_RECORDS).is_file() and not hook:
            say(f"NOTE    {_superseded(r / PROJECT_RECORDS, central)}")
    conflicted_repos: set[Path] = set()
    # Merge every target into the local store before exporting any target, so a work_item whose
    # visibility flipped (private <-> shared) on another machine converges in one sync pass.
    merge_failed: set[Path] = set()
    for r, part in targets:
        if r in blocked:
            continue
        if part == "central":
            failed, notes, errors = _central_merge_only(user, r)
            if failed:
                merge_failed.add(r)
            for note in notes + errors:
                say(f"records {note}")
        else:
            _ch, notes, errors = _records_core(user, r, part, export=False, merge=True)
            if errors:
                merge_failed.add(r)
            for note in notes + errors:
                say(f"records {note}")
    for r, part in targets:
        if r in blocked or r in merge_failed:
            continue
        if part == "central":
            changed, notes, errors = _central_export_only(user, r)
            notes += errors
            n_conflicts = _central_conflicts(r)
            label = CENTRAL_PATTERN
        else:
            changed, notes = records(user, r, part, export=True, merge=False)
            label = USER_RECORDS if part == "user" else PROJECT_RECORDS
            n_conflicts = _conflict_count(r / label)
            if part == "user":
                cb_ch, cb_n, cb_e = _sync_person_callbacks(user, r, export=True, pull=pulling, push=pushing)
                changed = changed or cb_ch
                notes += cb_n
                problems.extend(cb_e)
        for note in notes:
            say(f"records {note}")
        if changed:
            say(f"records: {r / label} updated")
        if n_conflicts:
            conflicted_repos.add(r)
            needs.append(f"{r}: {n_conflicts} record(s) have unresolved merge conflicts; "
                         "settle them with `loome data conflicts` and `loome data resolve`")

    # 4. commit
    if person is not None and person_records and person not in blocked:
        ok, err = commit(person, list(PERSON_FILES), "loome sync: settings and records from this machine")
        if err:
            problems.append(f"{person}: commit failed: {err}")
        elif ok:
            say(f"committed in {person}")
    if central_sync is not None and central_sync not in blocked:
        ok, err = commit(central_sync, central_files(central_sync), "loome sync: records",
                         describe=_records_message)
        if err:
            problems.append(f"{central_sync}: commit failed: {err}")
        elif ok:
            say(f"committed {CENTRAL_PATTERN} in {central_sync}")
    for p in projects:
        if p in blocked:
            continue
        if hook == "pre-commit":
            if not _whole_index(p):
                say(f"NOTE    {p}: a partial commit; {PROJECT_RECORDS} goes into the next whole one")
                continue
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
        for r in synced + ([] if hook else projects):
            if r in pulled_failed:
                say(f"{r}: not pushed (pull failed)")
                continue
            if r in blocked:
                say(f"{r}: not pushed (rebase or merge in progress)")
                continue
            if r in conflicted_repos:
                say(f"{r}: not pushed (resolve record conflicts first)")
                continue
            head_before_push = git(r, "rev-parse", "HEAD").stdout.strip() if r == person else None
            done, note = push(r, central=True) if r == central_sync else push(r)
            say(f"{'pushed ' if done else ''}{r}: {note}")
            if done and r == person:
                now_ts = time.time()
                write_records_sync_state(user, last_pull_at=now_ts, last_push_at=now_ts, last_error=None)
                if git(r, "rev-parse", "HEAD").stdout.strip() != head_before_push:
                    _ch, cb_n, cb_e = _sync_person_callbacks(user, person, export=False, pull=pulling, push=False)
                    for note in cb_n:
                        say(f"records {note}")
                    problems.extend(cb_e)
                    if not hook and capture_ok:
                        ar = auto_restore_person(source, user, person, allow_dirty=True, out=out)
                        needs.extend(ar["needs"])
            if not done and note.startswith("push to "):
                is_central = r == central_sync
                part = "user" if r == person else "project"
                rel = USER_RECORDS if part == "user" else PROJECT_RECORDS
                if (_central_conflicts(r) if is_central else _conflict_count(r / rel)):
                    if is_central:
                        _central_core(user, r)
                    else:
                        records(user, r, part)
                    # Commit the re-exported conflict state so the next pull() does not see a dirty file.
                    _ok, err = commit(r, central_files(r) if is_central else [rel], "loome sync: records",
                                      describe=_records_message if is_central else None)
                    if err:
                        problems.append(f"{r}: commit failed: {err}")
                    needs.append(f"{r}: record(s) changed on both sides; settle them with "
                                 "`loome data conflicts` and `loome data resolve`")
                else:
                    problems.append(f"{r}: {note}")
    for p in problems:
        print(f"PROBLEM {p}", file=out)
    for n in needs:
        print(f"NEEDS YOU {n}", file=out)
    if problems:
        return EXIT_PROBLEM
    if not hook and (resolve_state_root(user)[0] / DEFERRED_STATE_NAME).is_file() \
            and not any(_unwritable(r) for r in synced):
        clear_deferred(user)  # the deferred writes are done (an export error is only a note)
    return EXIT_NEEDS_USER if needs else EXIT_OK
