"""Shared helpers: install scopes, hashing, git access, atomic writes, state root."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

LOOME_DIRNAME = ".loome"
LEDGER_NAME = "install-ledger.json"
LOCAL_NAME = "local"
# Machine-local bench state (holds a Codex login): never in the ledger, doctor skips it.
CODEX_BENCH_NAME = "codex-bench"
# In an install's local/: the checkout the install was last run from (machine-local, so
# it is not in the ledger, which a repo install commits).
SOURCE_RECORD = "install-source.json"
CONFIG_NAME = "config"
# Where restore lands the person layer (a checkout of the private env repo).
USER_NAME = "user"
CONFIG_FILE = "config/loome.json"
# A hook that could not write a sync target (a host sandbox) leaves this marker; the next plain
# sync clears it. core/hooks/session_rules.py reads the same name via common.read_deferred().
DEFERRED_STATE_NAME = "records-sync-deferred.json"
CATCH_UP = "python3 ~/.loome/install/loome.py sync"

# Source groups copied into the install root. dev/ is never installed.
INSTALLED_GROUPS = ("core", "profiles", "practices", "install", "adapters")
# install/templates/<rel> are copied to <root>/<rel> as user-owned files.
TEMPLATES_DIR = "install/templates"

EXCLUDED_NAMES = {"__pycache__", ".DS_Store", ".metadata_never_index", ".orca", "node_modules"}
EXCLUDED_SUFFIXES = (".pyc", ".pyo")


class LoomeError(Exception):
    """An error that stops a command before it changes anything (exit 2)."""


@dataclass(frozen=True)
class Scope:
    """Where an install lives and which host locations its pointers go to.

    user: root ~/.loome, pointers under $HOME (~/.claude/..., ~/.agents/...).
    repo: root <repo>/.loome, pointers under the repository root.
    """

    kind: str  # "user" or "repo"
    host: Path  # base for host pointer paths
    root: Path  # the install root (<host>/.loome)

    @property
    def ref(self) -> str:
        """How commands refer to the install root ({loome} in pointer values)."""
        return "~/.loome" if self.kind == "user" else LOOME_DIRNAME

    @property
    def ledger(self) -> Path:
        return self.root / LEDGER_NAME

    @property
    def local(self) -> Path:
        return self.root / LOCAL_NAME

    def label(self) -> str:
        return f"{self.kind} install at {self.root}"


def home() -> Path:
    # Path.home() honours $HOME, which is what tests rely on.
    return Path(os.path.expanduser("~")).resolve()


def user_scope() -> Scope:
    h = home()
    return Scope("user", h, h / LOOME_DIRNAME)


def repo_scope(path: Path) -> Scope:
    root = repo_root(path)
    return Scope("repo", root, root / LOOME_DIRNAME)


def active_scope(cwd: Path | None) -> Scope | None:
    """The install in use at cwd: a repo install wins inside its repo."""
    cwd_ok = False
    if cwd is not None:
        try:
            cwd_ok = cwd.is_dir()
        except OSError:
            cwd_ok = False
    if cwd_ok and cwd is not None:
        proc = safe_git(cwd, "rev-parse", "--show-toplevel", check=False)
        if proc.returncode == 0:
            repo = Path(proc.stdout.strip()).resolve()
            if (repo / LOOME_DIRNAME / LEDGER_NAME).is_file():
                return Scope("repo", repo, repo / LOOME_DIRNAME)
    user = user_scope()
    if user.ledger.is_file():
        return user
    return None


def is_excluded(path: Path) -> bool:
    return any(part in EXCLUDED_NAMES for part in path.parts) or path.name.endswith(
        EXCLUDED_SUFFIXES
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def is_executable(path: Path) -> bool:
    return os.access(path, os.X_OK)


# Git config overrides for read-only inspection of repositories that may be untrusted:
# prevent repo-configured fsmonitor, hooks, external diff drivers or pagers from executing.
SAFE_GIT_CONFIG = (
    "-c", "core.fsmonitor=false",
    "-c", "core.hooksPath=/dev/null",
    "-c", "diff.external=",
    "-c", "core.pager=cat",
)


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise LoomeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc


def safe_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run git without obeying repo-local config hooks (fsmonitor, hooksPath, diff.external)."""
    return git(repo, *SAFE_GIT_CONFIG, *args, check=check)


def repo_root(path: Path) -> Path:
    proc = safe_git(path, "rev-parse", "--show-toplevel", check=False)
    if proc.returncode != 0:
        raise LoomeError(f"{path} is not inside a git work tree")
    return Path(proc.stdout.strip()).resolve()


def is_ignored(repo: Path, rel: str) -> bool:
    """True if git ignores rel (the path need not exist)."""
    proc = safe_git(repo, "check-ignore", "-q", "--no-index", rel, check=False)
    return proc.returncode == 0


def write_atomic(path: Path, data: bytes, executable: bool = False,
                 mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, mode if mode is not None else (0o755 if executable else 0o644))
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def dump_json(obj) -> bytes:
    return (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def rmdir_empty(path: Path, stop: Path) -> None:
    """Remove empty directories from path upwards, staying strictly inside stop."""
    while path != stop and stop in path.parents and path.is_dir() and not any(path.iterdir()):
        path.rmdir()
        path = path.parent


def resolve_state_root(scope: Scope) -> tuple[Path, str]:
    """State root of an install: LOOME_STATE_ROOT > its config state_root > its local/.

    Relative values resolve against the scope's host (repo root or $HOME).
    Nothing is created here.
    """
    env = os.environ.get("LOOME_STATE_ROOT")
    if env:
        return _resolve(scope.host, env), "LOOME_STATE_ROOT"
    cfg_path = scope.root / CONFIG_FILE
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            raise LoomeError(f"cannot read {cfg_path}: {exc}") from exc
        value = cfg.get("state_root") if isinstance(cfg, dict) else None
        if isinstance(value, str) and value.strip():
            return _resolve(scope.host, value), f"{scope.ref}/{CONFIG_FILE} state_root"
    return scope.local, "default"


def _resolve(base: Path, value: str) -> Path:
    p = Path(value).expanduser()
    return p if p.is_absolute() else base / p


def read_deferred(scope: Scope) -> dict | None:
    """The deferred-sync marker a hook left, or None."""
    if (scope.root / CONFIG_FILE).is_symlink():
        return None
    try:
        path = resolve_state_root(scope)[0] / DEFERRED_STATE_NAME
        if path.is_symlink() or not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (LoomeError, OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def is_placeholder_value(value: object) -> bool:
    """True when value is empty or an unreplaced `<...>` template placeholder."""
    if not isinstance(value, str):
        return True
    s = value.strip()
    return not s or (s.startswith("<") and s.endswith(">"))


def discover_intake_adapters(root: Path) -> list[dict]:
    """Discover intake adapter metadata from `adapters/*/intake/channel.json` without naming tools."""
    adapters_dir = root / "adapters"
    if adapters_dir.is_symlink() or not adapters_dir.is_dir():
        return []
    out: list[dict] = []
    for channel_path in sorted(adapters_dir.glob("*/intake/channel.json")):
        intake_dir = channel_path.parent
        adapter_dir = intake_dir.parent
        if any(p.is_symlink() for p in (adapter_dir, intake_dir, channel_path)):
            continue
        adapter = adapter_dir.name
        entry: dict = {
            "adapter": adapter,
            "adapter_dir": adapter_dir,
            "channel_path": channel_path,
            "source": None,
            "requirements_provider": None,
            "default_rules": [],
            "callback_hooks": None,
            "callback_handler": None,
            "error": None,
        }
        try:
            data = json.loads(channel_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            entry["error"] = f"invalid JSON ({exc})"
            out.append(entry)
            continue
        if not isinstance(data, dict):
            entry["error"] = "channel.json must be a JSON object"
            out.append(entry)
            continue
        src = data.get("source")
        if not isinstance(src, str) or not src.strip():
            entry["error"] = "channel.json must declare a non-empty string 'source'"
            out.append(entry)
            continue
        entry["source"] = src.strip()
        rp = data.get("requirements_provider")
        if rp is not None:
            if not isinstance(rp, str) or not rp.strip():
                entry["error"] = "channel.json 'requirements_provider' must be a non-empty string"
                out.append(entry)
                continue
            entry["requirements_provider"] = rp.strip()
        raw_rules = data.get("default_rules", [])
        if not isinstance(raw_rules, list):
            entry["error"] = "channel.json 'default_rules' must be a list"
            out.append(entry)
            continue
        entry["default_rules"] = raw_rules
        for key in ("callback_hooks", "callback_handler"):
            val = data.get(key)
            if val is not None:
                if not isinstance(val, str) or not val.strip():
                    entry["error"] = f"channel.json '{key}' must be a non-empty relative path"
                    break
                entry[key] = val.strip()
        out.append(entry)
    return out
