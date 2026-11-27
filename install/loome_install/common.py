"""Shared helpers: paths, hashing, git access, atomic writes, state root."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path

LOOME_DIR = ".loome"
LEDGER_PATH = ".loome/install-ledger.json"
LOCAL_DIR = ".loome/local"
CONFIG_DIR = ".loome/config"
CONFIG_FILE = ".loome/config/loome.json"

# Source groups copied into the target's .loome/. dev/ is never installed.
INSTALLED_GROUPS = ("core", "profiles", "practices", "install", "adapters")
# install/templates/<rel> are copied to .loome/<rel> as user-owned files.
TEMPLATES_DIR = "install/templates"

EXCLUDED_NAMES = {"__pycache__", ".DS_Store"}
EXCLUDED_SUFFIXES = (".pyc", ".pyo")


class LoomeError(Exception):
    """An error that stops a command before it changes anything (exit 2)."""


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


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
    )
    if check and proc.returncode != 0:
        raise LoomeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc


def repo_root(path: Path) -> Path:
    proc = git(path, "rev-parse", "--show-toplevel", check=False)
    if proc.returncode != 0:
        raise LoomeError(f"{path} is not inside a git work tree")
    return Path(proc.stdout.strip()).resolve()


def is_ignored(repo: Path, rel: str) -> bool:
    """True if git ignores rel (the path need not exist)."""
    proc = git(repo, "check-ignore", "-q", "--no-index", rel, check=False)
    return proc.returncode == 0


def write_atomic(path: Path, data: bytes, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, 0o755 if executable else 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def dump_json(obj) -> bytes:
    return (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def resolve_state_root(repo: Path) -> tuple[Path, str]:
    """State root order: LOOME_STATE_ROOT > config state_root > .loome/local/.

    Relative values are resolved against the repository root. Nothing is
    created here; callers decide whether to create the directory.
    """
    env = os.environ.get("LOOME_STATE_ROOT")
    if env:
        return _resolve(repo, env), "LOOME_STATE_ROOT"
    cfg_path = repo / CONFIG_FILE
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            raise LoomeError(f"cannot read {CONFIG_FILE}: {exc}") from exc
        value = cfg.get("state_root") if isinstance(cfg, dict) else None
        if isinstance(value, str) and value.strip():
            return _resolve(repo, value), f"{CONFIG_FILE} state_root"
    return repo / LOCAL_DIR, "default"


def _resolve(repo: Path, value: str) -> Path:
    p = Path(value).expanduser()
    return p if p.is_absolute() else repo / p
