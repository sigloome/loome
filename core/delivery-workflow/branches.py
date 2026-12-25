"""Local branches and worktrees: an overview per requirement, and a cleanup that cannot lose work.

`delivery.py branches …`:
- `overview` (read-only): one row per requirement. A branch is placed by records only (project config, runs,
  bindings, record keys in its name, one TAPD story in its commits); anything else is "unregistered".
- `plan` (read-only): sorts every branch and worktree into cleanable, review or keep, with reasons.
- `clean --plan FILE` previews. `--apply <plan id>` first asks the owner (a HITL item, gate "delete") and stops;
  once that item is answered with "清理", the same command removes exactly the listed items that still pass every
  check at that moment. An answer counts once, for that list only. Each tip is saved under SAVED_PREFIX and in a record first, and only unforced
  git commands run.
- `restore <record id>` brings branches and worktrees back.

Cleanable means all of: every commit is in the upstream main branch or in a branch that stays; the worktree has
no change, untracked file, checked-out submodule or ignored file that cannot be rebuilt; nothing uses it; and it
is not protected. What cannot be determined counts as in use. Nothing here fetches.

Settings, `delivery.branches` in the project config (all optional):
  roots          folders whose repositories are covered (default: the project's own repository)
  requirements   {requirement ref: [integration branch or glob, or "repo:branch"]}
  protect        branch globs never offered for cleanup
  rebuilt        path globs of ignored files that tools make again, besides the built-in ones
  count_only     repository globs that are only counted: never sorted, and left out of the overview
  in_use_files   globs (relative to the project) of files that name worktrees in use, e.g. service manifests
Standard library only.
"""

from __future__ import annotations

import bisect
import datetime as dt
import fcntl
import fnmatch
import glob
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable

_STORE_DIR = Path(__file__).resolve().parent.parent / "store"
if str(_STORE_DIR) not in sys.path:
    sys.path.append(str(_STORE_DIR))
import model as store_model  # noqa: E402

import branch_sync
import personal_main
import stops as stops_mod
import worktree_bind
from core.handoff import hitl
from core.workflow.run_store import RunStore, default_db_path

store = stops_mod.store
SAVED_PREFIX = "refs/loome/saved/branches/"  # same private namespace as saved run folders: never pushed
IDLE_DAYS = 3.0
CLEANUP_KIND, CONFIRM, DECLINE = "branch_cleanup", "清理", "不清理"
ANY_AGE_DAYS = 3650
WORKERS = 8
CLOSED_RUNS = ("done", "cancelled")
STORY_RE = re.compile(r"--(?:story|bug|task)=(\d{5,})")
RECORD_RE = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{8}$")

# Ignored files that a build or an install makes again. Anything else that git ignores is shown to a person.
DEPENDENCY_DIRS = {"node_modules", ".pnpm-store", ".venv", "venv", "__pycache__", ".gradle", "Pods",
                   ".pytest_cache", ".mypy_cache", ".ruff_cache"}
REBUILT_FILES = (".DS_Store", "*.pyc", "*.class", "*.tsbuildinfo", ".eslintcache", ".stylelintcache")
# In an output folder only the kinds of file that compilers and bundlers write count as made again. A document, picture,
# archive or file of an unknown kind is shown to a person, whatever its name; `rebuilt` can name more.
BUILD_FILES = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".map", ".css", ".scss", ".less", ".wxss", ".wxml", ".wxs",
               ".class", ".jar", ".war", ".jar.original", ".war.original", ".o", ".a", ".so", ".dylib", ".wasm", ".woff",
               ".woff2", ".ttf", ".otf", ".eot", ".tsbuildinfo", ".pyc")
TOOL_DIRS = {".nyc_output", ".next", ".nuxt", ".vite", ".turbo", ".cache", ".parcel-cache", ".swc", ".expo", "DerivedData"}
MAVEN_DIRS = {"classes", "test-classes", "generated-sources", "generated-test-sources", "maven-status", "maven-archiver",
              "surefire-reports", "failsafe-reports"}  # under `target`
OUTPUT_DIRS = {"dist", "build", "target", "out", "coverage", *TOOL_DIRS}

TEXT = {
    "protected": "主干、集成分支、受保护分支或当前检出的分支", "excluded": "本次指定排除", "process": "有进程正在使用",
    "service": "服务槽位正在使用", "lease": "有租约提到它", "session": "有会话以它为工作目录", "run": "有未结束的运行",
    "task": "对应的任务未结束", "linked_from": "别的工作树链接到它的文件", "recent": "最近几天有提交或切换",
    "usage_unknown": "查不清是否在用，按在用处理", "unique_commits": "有只在这里的提交",
    "dirty": "有未提交或未跟踪的文件", "ignored_files": "有被忽略但不能自动重建的文件",
    "hidden_changes": "有被标记为不检查改动的文件", "submodule": "含已检出的子模块，git 不带强制会拒绝删除；或子模块目录里有文件",
    "nested_repo": "被忽略的目录里有别的仓库或工作树",
    "git_refuses": "领先于它跟踪的远端分支，git 不带强制会拒绝删除", "missing_folder": "登记的目录已不存在",
    "locked": "工作树已加锁", "in_progress": "有未完成的合并或变基", "unreadable": "读取失败",
}
KEEP = ("protected", "excluded", "process", "service", "lease", "session", "run", "task", "linked_from", "recent",
        "usage_unknown", "unique_commits")
GATES = {"acceptance": "验收", "permission": "授权", "decision": "决定", "shared_branch": "合并确认", "deploy": "部署确认",
         "db_write": "数据库确认", "delete": "删除确认", "outbound": "外发确认", "credentials": "登录或凭据",
         "physical": "真机操作", "user_pause": "已暂停"}


class BranchesError(Exception):
    """`code`: "usage", "state", "unconfirmed", "declined" or "partial" (some items failed; `extra` has the results)."""

    def __init__(self, message: str, code: str = "state", **extra: Any):
        super().__init__(message)
        self.code, self.extra = code, extra


# -- git ---------------------------------------------------------------------------------------


def _env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k.startswith("GIT_CONFIG")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1", LC_ALL="C")
    return env


def git(cwd: Path | str, *args: str, gitdir: Path | None = None) -> subprocess.CompletedProcess:
    """Git without repository hooks, file-system monitor or index refresh."""
    where = [f"--git-dir={gitdir}"] if gitdir else ["-C", str(cwd)]
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                           "-c", "status.showUntrackedFiles=normal", *where, *args],
                          capture_output=True, text=True, errors="surrogateescape", stdin=subprocess.DEVNULL, env=_env())


def _out(cwd: Path | str, *args: str) -> str:
    proc = git(cwd, *args)
    if proc.returncode != 0:
        raise BranchesError(f"git {' '.join(args[:3])} failed in {cwd}: {proc.stderr.strip()[:300]}")
    return proc.stdout


def _contains(repo: Path, ref: str, sha: str) -> bool:
    return git(repo, "merge-base", "--is-ancestor", sha, ref).returncode == 0


def _matches(repo: str, branch: str, pattern: str) -> bool:
    """`branch-glob` or `repo-glob:branch-glob` (a branch name cannot hold a colon)."""
    return store_model.match_branch_pattern(repo, branch, pattern)


def _within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _canon(text: str) -> str:
    """One spelling for names that macOS treats as the same: letter case and composed characters."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", text).casefold())


def _real(path: str) -> str:
    return _canon(os.path.realpath(os.path.expanduser(path)))


def _spellings(path: str) -> set[str]:
    """`path` as git writes it and as the system resolves it (also /tmp for macOS's /private/tmp)."""
    both = {_canon(path), _real(path)}
    return both | {p.removeprefix("/private") for p in both}


# -- repositories ------------------------------------------------------------------------------


def find_repos(roots: Iterable[str | Path], *, strict: bool = False) -> list[dict]:
    """The repositories at or directly under `roots`, once each: a linked worktree counts as its repository."""
    found: dict[str, dict] = {}
    for root in roots:
        base = Path(root).expanduser()
        if not base.is_dir():
            raise BranchesError(f"no such folder: {base}", "usage")
        here = [base] if (base / ".git").exists() else sorted(p for p in base.iterdir() if (p / ".git").exists())
        for path in here:
            proc = git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
            if proc.returncode != 0:
                if strict:
                    raise BranchesError(f"git cannot read {path}: {proc.stderr.strip()[:200]}")
                continue
            common = Path(proc.stdout.strip()).resolve()
            name = common.parent.name if common.name == ".git" else common.name
            found.setdefault(str(common), {"repo": name, "common": common})
    names = [r["repo"] for r in found.values()]
    for r in found.values():
        if names.count(r["repo"]) > 1:  # two folders of one name under different roots
            r["repo"] = f"{r['common'].parents[1].name}/{r['repo']}"
    return sorted(found.values(), key=lambda r: r["repo"])


def _worktrees(common: Path) -> list[dict]:
    """`git worktree list`; the first entry is the repository's own checkout (`main`)."""
    out: list[dict] = []
    for block in _out(common, "worktree", "list", "--porcelain", "-z").split("\0\0"):
        fields = dict((f.split(" ", 1) + [""])[:2] for f in block.split("\0") if f)
        if "worktree" in fields:
            branch = fields.get("branch", "")
            out.append({"path": fields["worktree"], "head": fields.get("HEAD"), "main": not out,
                        "branch": branch[len("refs/heads/"):] if branch.startswith("refs/heads/") else None,
                        "locked": "locked" in fields, "bare": "bare" in fields})
    return out


def _heads(common: Path) -> list[dict]:
    rows = []
    fields = "%(refname)%09%(objectname)%09%(upstream)%09%(symref)"
    for line in _out(common, "for-each-ref", f"--format={fields}", "refs/heads").splitlines():
        ref, sha, upstream, target = line.split("\t")
        rows.append({"branch": ref[len("refs/heads/"):], "sha": sha, "upstream": upstream or None,
                     "symref": target.removeprefix("refs/heads/") or None})
    return rows


def _base(common: Path) -> tuple[str, str] | None:
    """(full ref, commit) of the upstream main branch as this machine last saw it."""
    try:
        name, sha, _ = personal_main._resolve_base(common, "origin", None)
    except personal_main.PersonalMainError:
        return None
    full = git(common, "rev-parse", "--symbolic-full-name", name).stdout.strip()
    return full or name, sha


def _remote_at(common: Path, base: str | None) -> str | None:
    """When the upstream main branch was last fetched. Each worktree keeps its own FETCH_HEAD."""
    if not base or not base.startswith("refs/remotes/"):
        return None
    want, newest = f"branch '{base.split('/', 3)[3]}' of ", _last_entry(common / "logs" / base)  # last change, at least
    for path in (common / "FETCH_HEAD", *common.glob("worktrees/*/FETCH_HEAD")):
        try:
            if want in path.read_text(encoding="utf-8", errors="replace"):
                newest = max(newest, path.stat().st_mtime)
        except OSError:
            continue
    return _iso(newest) if newest else None


def _iso(t: float) -> str:
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# -- what is in use ------------------------------------------------------------------------------


def _utf8() -> dict[str, str]:
    """ps and lsof escape other alphabets in a C locale."""
    return {**os.environ, "LC_ALL": "en_US.UTF-8"}


def _ps() -> dict[int, dict]:
    proc = subprocess.run(["ps", "-axww", "-o", "pid=,ppid=,uid=,stat=,args="], capture_output=True,
                          encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, env=_utf8())
    rows = {}
    for line in proc.stdout.splitlines():
        parts = line.split(None, 4)
        if len(parts) >= 4 and int(parts[2]) == os.getuid():
            rows[int(parts[0])] = {"ppid": int(parts[1]), "stat": parts[3], "args": parts[4] if len(parts) > 4 else ""}
    if proc.returncode != 0 or os.getpid() not in rows:
        raise BranchesError("cannot list processes (a sandbox hides them; run this command outside it)")
    return rows


class Processes:
    """The user's processes: their open files (with working directories) and command lines.

    A process that exists but whose files cannot be listed makes the whole answer unknown."""

    def __init__(self) -> None:
        before = _ps()
        proc = subprocess.run(["lsof", "-n", "-P", "-w", "-u", str(os.getuid()), "-F", "pn"], capture_output=True,
                              stdin=subprocess.DEVNULL, env=_utf8())
        listing = re.sub(rb"\\x([0-9a-f]{2})", lambda m: bytes([int(m[1], 16)]), proc.stdout).decode("utf-8", "replace")
        seen, files = set(), set()
        for line in listing.split("\n"):
            if line.startswith("p"):
                seen.add(int(line[1:]))
            elif line.startswith("n/"):
                files.add(_canon(line[1:]))
        after = _ps()
        hidden = [p for p in before.keys() & after.keys() if p not in seen and not set(after[p]["stat"]) & set("ZE")]
        if hidden:
            raise BranchesError(f"cannot see the open files of {len(hidden)} processes")
        self.files = sorted(files)
        mine, pid = set(), os.getpid()
        while pid in before and pid not in mine:  # this command and what started it name paths without using them
            mine.add(pid)
            pid = before[pid]["ppid"]
        self.args = _readable("\n".join(r["args"] for p, r in before.items() if p not in mine))

    def uses(self, paths: set[str]) -> bool:
        """`paths`: the spellings of one folder."""
        for path in paths:
            for want in (path, path + "/"):
                i = bisect.bisect_left(self.files, want)
                if i < len(self.files) and (self.files[i] == path or self.files[i].startswith(path + "/")):
                    return True
        return _names_path(self.args, paths)


HOME_RE = re.compile(r"(?<![A-Za-z0-9_/.])(?:~|\$HOME|\$\{HOME\})(?=/)")
PATH_CHARS = 4096


def _readable(text: str) -> str:
    """`text` in one spelling, followed by where the paths in it that go through links really are."""
    text = _canon(re.sub("//+", "/", HOME_RE.sub(lambda m: os.path.expanduser("~"), text)))
    return "\n".join([text, *sorted(_canon(p) for p in _resolved(text))])


def _resolved(text: str) -> set[str]:
    """Every path in `text` that goes through a link or `..`, resolved, with the words after it.

    Where a path ends is decided by the folders on disk: names hold spaces, and text stands next to them without one."""
    kinds: dict[str, str | None] = {}
    listed: dict[str, list[tuple[str, str]] | None] = {}
    out: set[str] = set()

    def kind(path: str) -> str | None:
        if path not in kinds:
            try:
                kinds[path] = "link" if stat.S_ISLNK(os.lstat(path).st_mode) else "plain"
            except (OSError, ValueError):
                kinds[path] = None
        return kinds[path]

    def names(folder: str, part: str) -> list[tuple[str, str]]:
        """The entries that could start `part`."""
        if folder not in listed:
            try:
                listed[folder] = [(_canon(e.name), e.name) for e in _scan(folder)]
            except OSError:
                listed[folder] = None
        if listed[folder] is None:  # macOS refuses to list other apps' folders: try the names instead
            return [(part[:n], part[:n]) for n in range(1, len(part) + 1) if kind(os.path.join(folder, part[:n]))]
        return listed[folder]

    def walk(here: str, rest: str) -> None:
        rest = rest.lstrip("/")
        part = rest.partition("/")[0]
        exact = part and kind(os.path.join(here, part))
        for spelled, name in [(part, part)] if exact or part == ".." else [n for n in names(here, part) if rest.startswith(n[0])]:
            path, after = os.path.join(here, name), rest[len(spelled):]
            if name in (".", "..") or kind(path) == "link":
                path = os.path.normpath(path) if name in (".", "..") else os.path.realpath(path)
                out.add(path + after)
            if after.startswith("/"):
                walk(path, after)

    for line in set(text.split("\n")):
        for m in re.finditer("/", line):
            walk("/", line[m.start():m.start() + PATH_CHARS])
    return out


def _strings(value: Any) -> list[str]:
    """Every string in parsed JSON, keys too."""
    if isinstance(value, dict):
        return [x for k, v in value.items() for x in (str(k), *_strings(v))]
    if isinstance(value, list):
        return [x for v in value for x in _strings(v)]
    return [value] if isinstance(value, str) else []


def _file_text(path: Path) -> str:
    """The text of a lease or manifest. JSON is read as data: its escapes hide other alphabets."""
    raw = path.read_text(encoding="utf-8")
    rows = [raw] if path.suffix == ".json" else raw.splitlines() if path.suffix == ".jsonl" else None
    if rows is None:
        return _readable(raw)
    found = [x for row in rows if row.strip() for x in _strings(json.loads(row))]
    return _readable("\n".join(found))


# Only ASCII letters continue a name: Chinese text is written next to it without a space.
def _names_path(text: str, paths: set[str]) -> bool:
    """One of these spellings, or something below it, is named in `text` (from `_readable`)."""
    return any(re.search(re.escape(p) + r"(?![A-Za-z0-9_-])", text) for p in paths)


def _names_branch(text: str, branch: str) -> bool:
    return re.search(r"(?:^|[^A-Za-z0-9_./-]|refs/heads/|origin/)" + re.escape(_canon(branch)) + r"(?![A-Za-z0-9_/-])",
                     text, re.M) is not None


_DESCRIBED: dict[tuple, dict] = {}  # transcripts by path, time and size: they are many and rarely change


def _describe(port: Any, path: Path) -> dict:
    st = os.stat(path)
    key = (str(path), st.st_mtime_ns, st.st_size)
    if key not in _DESCRIBED:
        _DESCRIBED[key] = port.describe(path)
    return _DESCRIBED[key]


class Usage:
    """Everything that can be using a worktree or a branch. `problems` not empty: nothing is known to be free."""

    def __init__(self, conf: Any, sr: Path, db: Any, lease_dir: Path | None, idle_days: float):
        self.problems: list[str] = []
        self.dirs: list[tuple[str, str, str]] = []   # (code, who, directory)
        self.names: list[tuple[str, str, str]] = []  # (code, who, branch)
        self.texts: list[tuple[str, str, str]] = []  # (code, who, text naming paths or branches)
        self.entries: list[dict] = []                # open records
        self.processes: Processes | None = None
        for name, fn in (("services", lambda: self._services(conf)),
                         ("leases", lambda: self._leases(lease_dir)), ("runs", lambda: self._runs(sr)),
                         ("sessions", lambda: self._sessions(idle_days)), ("tasks", lambda: self._tasks(sr, db)),
                         ("processes", self._processes)):  # last: they change fastest
            try:
                fn()
            except Exception as exc:  # noqa: BLE001 - an unreadable source means unknown, never free
                self.problems.append(f"{name}: {exc}")

    def _processes(self) -> None:
        self.processes = Processes()

    def _add(self, code: str, who: str, path: Any, branch: Any) -> None:
        if isinstance(path, str) and path:
            self.dirs.append((code, who, _real(path)))
        if isinstance(branch, str) and branch:
            self.names.append((code, who, _canon(branch.removeprefix("refs/heads/"))))

    def _services(self, conf: Any) -> None:
        for pattern in (conf.delivery.get("branches") or {}).get("in_use_files") or []:
            for path in _glob(conf.root / Path(pattern).expanduser()):
                self.texts.append(("service", path.parent.name, _file_text(path)))

    def _leases(self, lease_dir: Path | None) -> None:
        for e in sorted(_scan(str(lease_dir)), key=lambda e: e.name) if lease_dir else []:
            if e.name.endswith((".json", ".queue.jsonl")):  # expired ones and waiters too
                self.texts.append(("lease", e.name.split(".")[0], _file_text(Path(e.path))))

    def _runs(self, sr: Path) -> None:
        path = default_db_path(sr)
        if _exists(path):
            for row in RunStore(path, read_only=True).list_runs(limit=10 ** 6):
                if row["status"] not in CLOSED_RUNS:
                    self._add("run", row["run_id"], row.get("worktree"), row.get("branch"))

    def _sessions(self, idle_days: float) -> None:
        days = max(1, int(idle_days + 0.999))
        root = Path(os.environ.get(stops_mod.ADAPTERS_ENV) or stops_mod.LOOME_ROOT / "adapters")
        listed, readers = stops_mod._session_ports(), stops_mod._transcript_ports()
        if len(listed) < len(list(root.glob("*/stops/sessions.py"))) or len(readers) < len(list(root.glob("*/transcripts/transcripts.py"))):
            raise BranchesError("a host's session reader does not load")
        for port in (*listed, *readers):  # the readers skip what they cannot read
            if not hasattr(port, "session_roots"):
                raise BranchesError(f"{port.__name__} does not tell where it looks (session_roots)")
            for folder in port.session_roots(os.environ):
                _all_readable(folder, parse=port in listed)
        for port in listed:
            for s in port.sessions(os.environ, since_days=ANY_AGE_DAYS):  # an idle session can still be resumed there
                self._add("session", s.get("session") or s.get("listed") or "?", s.get("cwd"), s.get("branch"))
        for port in readers:
            for path in port.discover_transcripts(os.environ, since_days=days):
                s = _describe(port, path)
                self._add("session", s.get("session_id") or path.stem, s.get("cwd"), s.get("git_branch"))

    def _tasks(self, sr: Path, db: Any) -> None:
        for ref, issue in store.load_issues(sr).items():
            if store.is_done(issue) or (issue.get("work") or {}).get("closed"):
                continue
            for b in issue["sessions"]:
                self._add("task", ref, b.get("cwd"), b.get("branch"))
        self.entries = [e for e in record_entries(sr, db) if e.get("status") not in store.CLOSED_STATUSES]

    def of(self, branch: str | None, path: str | None) -> list[dict]:
        """Reasons why this branch or worktree counts as in use."""
        if self.problems:
            return [_why("usage_unknown", "; ".join(self.problems)[:200])]
        hits: dict[str, set[str]] = {}
        paths = _spellings(path) if path else set()
        if path and self.processes and self.processes.uses(paths):
            hits["process"] = set()
        for code, who, d in self.dirs:
            if any(_within(d, p) for p in paths):
                hits.setdefault(code, set()).add(who)
        for code, who, name in self.names:
            if branch and name == _canon(branch):
                hits.setdefault(code, set()).add(who)
        for code, who, text in self.texts:
            if _names_path(text, paths) or (branch and _names_branch(text, branch)):
                hits.setdefault(code, set()).add(who)
        for e in self.entries:
            if any(store._has_token(n, k) for n in (branch, Path(path).name if path else None) for k in e.get("keys") or []):
                hits.setdefault("task", set()).add(e["ref"])
        return [_why(code, ", ".join(sorted(who)[:5])) for code, who in hits.items()]


def _glob(pattern: Path) -> list[Path]:
    """`Path.glob` without `**` that raises on a folder it cannot list."""
    found = [Path(pattern.anchor)]
    for part in pattern.parts[1:]:
        if part == "**":
            raise BranchesError(f"in_use_files: `**` is not supported in {pattern}", "usage")
        if glob.has_magic(part):
            found = [Path(e.path) for f in found for e in sorted(_scan(str(f)), key=lambda e: e.name) if fnmatch.fnmatchcase(e.name, part)]
        else:
            found = [f / part for f in found if _exists(f / part)]
    return found


def _exists(path: Path) -> bool:
    """False only when it is known not to be there."""
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def _all_readable(root: Path, *, parse: bool) -> None:
    """Raise unless every session file below `root` can be read. A missing folder holds none; a linked one is skipped
    by the readers, so what it holds is unknown. `parse`: the files are one JSON document each."""
    if root.is_symlink():
        raise BranchesError(f"{root} is a link, which the session reader skips")
    if not _exists(root):
        return
    for here, _, files in os.walk(root, onerror=_raise):
        for name in files:
            path = os.path.join(here, name)
            if not name.endswith(".json" if parse else ".jsonl"):
                continue
            try:
                with open(path, "rb") as fh:
                    if parse:
                        json.load(fh)
            except FileNotFoundError:  # removed meanwhile
                continue
            except ValueError as exc:
                raise BranchesError(f"cannot read {path}: {exc}") from exc


def _records(db: Any) -> list[dict]:
    """The records stop control indexes, loading all of them without a hard cap."""
    return list(db.q(kind="work_item", limit=0) or [])


def record_entries(sr: Path, db: Any) -> list[dict]:
    """Records with their keys: the live store, plus what only the saved index still knows."""
    live = stops_mod.index_entries(_records(db)) if db is not None else []
    known = {e["ref"] for e in live}
    saved = store.stops_dir(sr) / store.INDEX_FILE
    if _exists(saved):
        try:
            json.loads(saved.read_text(encoding="utf-8"))  # load_index takes a broken file for an empty one
        except ValueError as exc:
            raise BranchesError(f"cannot read {saved}: {exc}") from exc
    return live + [e for e in store.load_index(sr)["issues"] if isinstance(e, dict) and e.get("ref") and e["ref"] not in known]


def _why(code: str, detail: str = "") -> dict:
    return {"code": code, "text": TEXT[code], **({"detail": detail} if detail else {})}


# -- one worktree --------------------------------------------------------------------------------


def _made_again(parts: list[str]) -> bool:
    """Whether a build writes this file (path parts below the worktree) of an output folder."""
    *above, name = parts
    if name.lower().startswith(".env"):
        return False
    return (name.lower().endswith(BUILD_FILES) or any(fnmatch.fnmatchcase(name, g) for g in REBUILT_FILES)
            or bool(set(above) & TOOL_DIRS) or any(a == "target" and b in MAVEN_DIRS for a, b in zip(above, above[1:])))


def _is_rebuilt(rel: str, rebuilt: Iterable[str]) -> bool:
    return any(fnmatch.fnmatchcase(rel, p) for g in rebuilt for p in (g, g + "/*", "*/" + g))


def _raise(exc: OSError) -> None:
    raise exc


def _ignored_odd(root: Path, rel: str, rebuilt: Iterable[str]) -> list[str]:
    """The files under an ignored entry (`rel`, a folder ends with `/`) that tools are not known to make again."""
    rel = rel.rstrip("/")
    parts = rel.split("/")
    name, top = parts[-1], root / rel
    if any(p in DEPENDENCY_DIRS for p in parts):
        return []
    if name.lower().startswith(".env"):
        return [rel]
    if _is_rebuilt(rel, rebuilt) or any(fnmatch.fnmatchcase(name, g) for g in REBUILT_FILES):
        return []
    folder = top.is_dir() and not top.is_symlink()
    if not any(p in OUTPUT_DIRS for p in parts):
        # An unknown folder is judged by what is in it; an empty one holds nothing.
        return [x for e in sorted(os.scandir(top), key=lambda e: e.name)
                for x in _ignored_odd(root, f"{rel}/{e.name}", rebuilt)] if folder else [rel]
    if not folder:
        return [] if _made_again(parts) else [rel]
    for here, dirs, files in os.walk(top, onerror=_raise):
        dirs[:] = [d for d in dirs if d not in DEPENDENCY_DIRS]
        at = Path(here).relative_to(root)
        for n in files:
            if not _made_again([*at.parts, n]) and not (_is_rebuilt(str(at / n), rebuilt) and not n.lower().startswith(".env")):
                return [str(at / n)]
    return []


def _inner_repo(root: Path, rel: str) -> str | None:
    """A repository or linked worktree below an ignored folder: removing the folder would take its history along."""
    top = root / rel.rstrip("/")
    for here, dirs, files in os.walk(top, onerror=_raise) if top.is_dir() and not top.is_symlink() else ():
        if ".git" in dirs or ".git" in files or ("HEAD" in files and {"objects", "refs"} <= set(dirs)):
            return str(Path(here).relative_to(root))
    return None


def worktree_reasons(wt: dict, rebuilt: Iterable[str] = ()) -> list[dict]:
    """Why a person must look at this worktree before it can go."""
    path = Path(wt["path"])
    if wt["locked"]:
        return [_why("locked")]
    if not path.is_dir():
        return [_why("missing_folder")]
    status = git(path, "status", "--porcelain", "-z", "--untracked-files=normal", "--ignore-submodules=none")
    gitdir = git(path, "rev-parse", "--absolute-git-dir")
    shown = git(path, "rev-parse", "--show-toplevel")
    flags = git(path, "ls-files", "-v", "-z")
    links = git(path, "ls-files", "-s", "-z")
    ignored = git(path, "ls-files", "-o", "-i", "--exclude-standard", "--directory", "-z")
    for proc in (status, gitdir, shown, flags, links, ignored):
        if proc.returncode != 0:
            return [_why("unreadable", proc.stderr.strip()[:200])]
    if _real(shown.stdout.rstrip("\n")) != _real(str(path)):
        return [_why("unreadable", "git 读的是另一个目录")]
    if status.stdout:
        return [_why("dirty", f"{len([x for x in status.stdout.split(chr(0)) if x])} 项")]
    own = Path(gitdir.stdout.strip())
    if any((own / n).exists() for n in ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD",
                                        "REVERT_HEAD", "BISECT_LOG")):
        return [_why("in_progress")]
    hidden = [x[2:] for x in flags.stdout.split("\0") if x and (x[0].islower() or x[0] == "S")]
    if hidden:
        return [_why("hidden_changes", f"{len(hidden)} 项")]
    modules = [x.split("\t", 1)[1] for x in links.stdout.split("\0") if x.startswith("160000 ")]
    try:
        if (own / "modules").is_dir() or any(  # git status does not look into a submodule that is not checked out
                os.path.lexists(path / m) and ((path / m).is_symlink() or os.listdir(path / m)) for m in modules):
            return [_why("submodule")]
        odd = sorted({o for x in ignored.stdout.split("\0") if x for o in _ignored_odd(path, x, rebuilt)})
        inner = next(filter(None, (_inner_repo(path, x) for x in ignored.stdout.split("\0") if x)), None)
    except OSError as exc:
        return [_why("unreadable", str(exc)[:200])]
    if inner:
        return [_why("nested_repo", inner)]
    return [_why("ignored_files", "、".join(odd[:8]) + (f" 等 {len(odd)} 项" if len(odd) > 8 else ""))] if odd else []


def _last_touched(common: Path, branch: str | None, wt: dict | None) -> float:
    """The newest reflog entry of the branch and of its worktree: commits, resets and switches."""
    logs = [common / "logs/refs/heads" / branch] if branch else []
    if wt and not wt["main"]:
        own = git(wt["path"], "rev-parse", "--absolute-git-dir")
        logs += [Path(own.stdout.strip()) / "logs/HEAD"] if own.returncode == 0 else []
    return max(map(_last_entry, logs), default=0.0)


def _last_entry(log: Path) -> float:
    """The time of a reflog's last entry, 0 without one, now when it cannot be read."""
    try:
        last = log.read_text(encoding="utf-8", errors="replace").rstrip("\n").rsplit("\n", 1)[-1]
        return float(last.split("\t", 1)[0].rsplit(" ", 2)[-2]) if last else 0.0
    except (FileNotFoundError, NotADirectoryError):
        return 0.0
    except (OSError, ValueError, IndexError):  # it exists but cannot be read: count it as just used
        return time.time()


def _look(conf: Any, sr: Path, db: Any, lease_dir: Path | None, idle_days: float,
          repos: list[Path]) -> tuple[Usage, dict[str, set[str]]]:
    """What is in use now, and the links between worktrees. Links that cannot be read make use unknown."""
    links: dict[str, set[str]] = {}
    problems = []
    try:
        links = _all_links(conf, repos)
    except (BranchesError, OSError) as exc:
        problems.append(f"links: {exc}")
    usage = Usage(conf, sr, db, lease_dir, idle_days)  # last: processes change fastest
    usage.problems += problems
    return usage, links


def _all_links(conf: Any, repos: list[Path]) -> dict[str, set[str]]:
    """Links into worktrees, from every repository the project covers even when only some are being sorted."""
    known = {*repos, *(r["common"] for r in find_repos(_roots(conf, None), strict=True))}
    return _links_between(sorted({t["path"] for c in known for t in _worktrees(c)}))


def _links_between(paths: list[str]) -> dict[str, set[str]]:
    """{worktree: the worktrees holding a link into it}: links at most one folder deep, and linked packages."""
    real, out = {_real(p): p for p in paths}, {}
    outer = {p for p in paths if any(o != p and _within(_real(o), _real(p)) for o in paths)}  # holds other worktrees

    def look(src: str) -> list[str]:
        folders = [src]
        for e in _scan(src):
            if e.is_dir(follow_symlinks=False) and (e.name == "node_modules" or e.name not in DEPENDENCY_DIRS):
                folders.append(e.path)
                if e.name == "node_modules":
                    folders += [x.path for x in _scan(e.path) if x.name.startswith("@") and x.is_dir(follow_symlinks=False)]
        hits = []
        for here in folders:
            for e in _scan(here):
                if e.is_symlink() and (src in outer or not _within(os.path.normpath(os.path.join(here, os.readlink(e.path))), src)):
                    target = Path(os.path.realpath(e.path))
                    hits.append(next((real[_canon(str(p))] for p in (target, *target.parents) if _canon(str(p)) in real), src))
        return hits

    with ThreadPoolExecutor(WORKERS) as pool:
        for src, owners in zip(paths, pool.map(look, paths)):
            for owner in set(owners) - {src}:
                out.setdefault(owner, set()).add(src)
    return out


def _scan(path: str) -> list[os.DirEntry]:
    try:
        with os.scandir(path) as it:
            return list(it)
    except (FileNotFoundError, NotADirectoryError):  # any other error may hide something: the caller stops on it
        return []


def _freed_bytes(path: str) -> int:
    """Disk space only this folder uses: a file with other hard links (a shared package store) frees nothing."""
    total = 0
    for here, dirs, files in os.walk(path):
        for name in files:
            try:
                st = os.lstat(os.path.join(here, name))
            except OSError:
                continue
            total += st.st_blocks * 512 if st.st_nlink == 1 else 0
    return total


# -- sorting a repository ----------------------------------------------------------------------


class Options:
    def __init__(self, conf: Any, *, exclude_branch=(), exclude_path=(), idle_days: float = IDLE_DAYS):
        self.delivery_cfg: dict[str, Any] = conf.delivery if isinstance(conf.delivery, dict) else {}
        section = self.delivery_cfg.get("branches") or {}
        self.requirements: dict[str, list[str]] = section.get("requirements") or {}
        self.protect = list(section.get("protect") or []) + [p for ps in self.requirements.values() for p in ps]
        self.count_only = list(section.get("count_only") or [])
        self.rebuilt = list(section.get("rebuilt") or [])
        self.exclude_branch = sorted(set(exclude_branch or ()))
        self.exclude_path = sorted({os.path.realpath(os.path.expanduser(p)) for p in exclude_path or ()})
        self.idle_days = idle_days

    def saved(self) -> dict:
        return {"exclude_branch": self.exclude_branch, "exclude_path": self.exclude_path, "idle_days": self.idle_days}


def _is_main_like(branch: str) -> bool:
    parts = branch.split("/")
    return branch in personal_main.RESERVED_BRANCHES or parts[0] in ("release", "hotfix") or (len(parts) == 3 and parts[2] == "master")


def _blocked(repo: str, common: Path, heads: list[dict], base: tuple[str, str] | None, u: dict, opts: Options, usage: Usage,
             links: dict[str, set[str]]) -> list[dict]:
    """Why this unit (a branch with its worktree, or a detached worktree) cannot go, whatever holds its commits."""
    branch, tree = u["branch"], u["tree"]
    path = tree["path"] if tree else None
    if tree and tree["main"]:
        return [_why("protected")]
    if branch and (_is_main_like(branch) or (base and base[0].startswith("refs/remotes/") and base[0].split("/", 3)[3] == branch)
                   or store_model.is_branch_protected(repo, branch, opts.delivery_cfg, include_requirements=True)
                   or any(h["branch"].startswith(branch + "--") for h in heads)  # others were made to go into it
                   or any(h["symref"] and branch in (h["branch"], h["symref"]) for h in heads)):
        return [_why("protected")]
    if (branch and any(_matches(repo, branch, p) for p in opts.exclude_branch)) or (
            path and any(_within(_real(path), _real(p)) for p in opts.exclude_path)):
        return [_why("excluded")]
    if (common / "reftable").is_dir():  # its reflogs are not files, so what is recent or only there stays unknown
        return [_why("usage_unknown", "reftable")]
    found = usage.of(branch, path)
    if path and links.get(path):
        found.append(_why("linked_from", f"{len(links[path])} 个工作树"))
    touched = _last_touched(common, branch, tree)
    if touched > time.time() - opts.idle_days * 86400:
        found.append(_why("recent", _iso(touched)))
    return found + (worktree_reasons(tree, opts.rebuilt) if tree else [])


def evaluate(repo: dict, opts: Options, usage: Usage, links: dict[str, set[str]]) -> list[dict]:
    """Every local branch (with its worktree) and every detached worktree, with a verdict and reasons."""
    name, common = repo["repo"], repo["common"]
    trees, heads, base = _worktrees(common), _heads(common), _base(common)
    aliases = {h["branch"] for h in heads if h["symref"]}  # another name for a branch holds nothing itself
    by_branch = {t["branch"]: t for t in trees if t["branch"]}
    units = [{**h, "tree": by_branch.get(h["branch"])} for h in heads]
    units += [{"branch": None, "sha": t["head"], "upstream": None, "tree": t}
              for t in trees if not t["branch"] and not t["main"] and not t["bare"]]

    def blocked(u: dict) -> list[dict]:
        return _blocked(name, common, heads, base, u, opts, usage, links)

    with ThreadPoolExecutor(WORKERS) as pool:
        reasons = list(pool.map(blocked, units))
        shas = sorted({u["sha"] for u in units})
        in_base = dict(zip(shas, pool.map(lambda s: bool(base) and _contains(common, base[1], s), shas)))
        rest = [s for s in shas if not in_base[s]]
        holders = dict(zip(rest, pool.map(lambda s: set(_out(
            common, "for-each-ref", "--contains", s, "--format=%(refname:lstrip=2)", "refs/heads").split("\n")) - {""} - aliases, rest)))

    sha_of = {h["branch"]: h["sha"] for h in heads}
    why = {u["branch"]: r for u, r in zip(units, reasons) if u["branch"]}

    def rank(b: str) -> tuple:  # which of several branches on one commit stays
        return (len(b), b)

    # A branch stays when something blocks it, or when nothing that stays could hold its commits: no branch
    # further ahead, and no better-ranked or blocked branch on the same commit. Containment is transitive, so every other
    # branch is held by one of these.
    stays = set()
    for b, sha in sha_of.items():
        if why[b]:
            stays.add(b)
        elif not in_base[sha]:
            same = [o for o in holders[sha] if sha_of.get(o) == sha]  # b itself at least: an alias is protected above
            ahead = [o for o in holders[sha] if o in sha_of and sha_of[o] != sha]
            if not ahead and not any(why[o] for o in same) and min(same, key=rank) == b:
                stays.add(b)

    items = []
    for u, found in zip(units, reasons):
        branch, sha, tree = u["branch"], u["sha"], u["tree"]
        keeper = None
        if in_base[sha]:
            keeper = {"ref": base[0], "sha": base[1]}
        else:
            held = sorted((holders[sha] & stays) - {branch}, key=lambda b: (why[b][:1] != [_why("protected")], *rank(b)))
            if held:
                keeper = {"ref": f"refs/heads/{held[0]}", "sha": sha_of[held[0]]}
        if not found and not keeper:
            found = [_why("unique_commits")]
        if not found and u["upstream"]:
            up = git(common, "rev-parse", "-q", "--verify", u["upstream"] + "^{commit}")
            if up.returncode == 0 and not _contains(common, up.stdout.strip(), sha):
                found = [_why("git_refuses")]
        codes = {r["code"] for r in found}
        items.append({"branch": branch, "sha": sha, "worktree": tree["path"] if tree else None,
                      "verdict": "cleanable" if not found else "keep" if codes & set(KEEP) else "review",
                      "reasons": found, "contained": bool(keeper), **({"kept_by": keeper} if not found else {})})
    return items


# -- plan ----------------------------------------------------------------------------------------


def _roots(conf: Any, roots: list[str] | None) -> list[str]:
    return roots or (conf.delivery.get("branches") or {}).get("roots") or [str(conf.root)]


def _plan_id(repos: list[dict], options: dict) -> str:
    rows = [[r["common"], i["branch"], i["worktree"], i["sha"]] for r in repos for i in r["items"] if i["verdict"] == "cleanable"]
    return hashlib.sha256(json.dumps([sorted(rows, key=str), options], sort_keys=True).encode()).hexdigest()[:12]


def plan(conf: Any, sr: Path, db: Any, lease_dir: Path | None, *, roots=None, exclude_branch=(), exclude_path=(),
         count_only=(), idle_days: float = IDLE_DAYS, sizes: bool = True, out: Path | None = None,
         limit: int = 20) -> tuple[dict, list[str]]:
    opts = Options(conf, exclude_branch=exclude_branch, exclude_path=exclude_path, idle_days=idle_days)
    repos, found = [], find_repos(_roots(conf, roots))
    usage, links = _look(conf, sr, db, lease_dir, idle_days, [r["common"] for r in found])
    warnings = [f"cannot tell what is in use, so nothing is cleanable: {p}" for p in usage.problems]
    for repo in found:
        row: dict[str, Any] = {"repo": repo["repo"], "common": str(repo["common"]), "count_only": False, "items": []}
        row.update(branches=len(_heads(repo["common"])), worktrees=len(_worktrees(repo["common"])))
        base = _base(repo["common"])
        row["remote_at"] = _remote_at(repo["common"], base[0] if base else None)
        if any(fnmatch.fnmatchcase(repo["repo"], p) for p in (*opts.count_only, *(count_only or ()))):
            row["count_only"] = True
        else:
            row["items"] = evaluate(repo, opts, usage, links)
        repos.append(row)
    ready = [i for r in repos for i in r["items"] if i["verdict"] == "cleanable"]
    if sizes:
        with_tree = [i for i in ready if i["worktree"]]
        with ThreadPoolExecutor(WORKERS) as pool:
            for item, size in zip(with_tree, pool.map(_freed_bytes, [i["worktree"] for i in with_tree])):
                item["bytes"] = size
    full = {"schema": 1, "id": _plan_id(repos, opts.saved()), "created_at": _iso(time.time()), "options": opts.saved(), "repos": repos}
    files = {}
    if out:
        out.mkdir(parents=True, exist_ok=True)
        files = {"plan": out / "plan.json", "list": out / "清单.md"}
        files["plan"].write_text(json.dumps(full, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        files["list"].write_text(to_markdown(full), encoding="utf-8")
    elif len(ready) > limit:
        warnings.append(f"showing {limit} of {len(ready)} cleanable items; pass --out DIR for the whole list")
    counts = [_counts(r) for r in repos]
    totals = {k: sum(c[k] for c in counts) for k in ("branches", "worktrees", "cleanable", "review", "keep", "bytes")}
    return {"id": full["id"], "created_at": full["created_at"], "totals": totals, "repos": counts,
            "cleanable": [{"repo": r["repo"], "branch": i["branch"], "worktree": i["worktree"], "kept_by": i["kept_by"]["ref"]}
                          for r in repos for i in r["items"] if i["verdict"] == "cleanable"][:limit],
            "files": {k: str(v) for k, v in files.items()}, "removed": 0}, warnings


def _counts(row: dict) -> dict:
    out = {k: row[k] for k in ("repo", "branches", "worktrees", "count_only", "remote_at")}
    out.update({v: sum(i["verdict"] == v for i in row["items"]) for v in ("cleanable", "review", "keep")})
    out["bytes"] = sum(i.get("bytes", 0) for i in row["items"])
    why: dict[str, int] = {}
    for i in row["items"]:
        for r in i["reasons"][:1]:  # each item once, under its first reason
            why[r["text"]] = why.get(r["text"], 0) + 1
    out["reasons"] = dict(sorted(why.items(), key=lambda kv: -kv[1]))
    return out


def _gib(n: int) -> str:
    return f"{n / 2 ** 30:.1f} GiB"


def _cell(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text)).replace("|", "\\|")


def to_markdown(full: dict) -> str:
    rows = [_counts(r) for r in full["repos"]]
    out = ["# 分支和工作树清理清单", "", f"生成于 {full['created_at']}，清单编号 `{full['id']}`。这只是预演，没有删除任何东西。", "",
           "| 仓库 | 分支 | 工作树 | 可清理 | 需人看 | 保留 | 可释放 | 远端信息时间 |", "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for c in rows:
        nums = ["只统计", "", "", ""] if c["count_only"] else [c["cleanable"], c["review"], c["keep"], _gib(c["bytes"])]
        out.append("| " + " | ".join(_cell(x) for x in (c["repo"], c["branches"], c["worktrees"], *nums, c["remote_at"] or "未知")) + " |")
    total = [sum(c[k] for c in rows) for k in ("branches", "worktrees", "cleanable", "review", "keep")]
    out += ["| 合计 | " + " | ".join(map(str, total)) + f" | {_gib(sum(c['bytes'] for c in rows))} | |", "",
            "一行是一个分支连同它的工作树；没有分支的工作树单独一行。"]
    for verdict, title in (("cleanable", "可清理"), ("review", "需人看"), ("keep", "保留")):
        out += ["", f"## {title}"]
        for r in full["repos"]:
            items = [i for i in r["items"] if i["verdict"] == verdict]
            if not items:
                continue
            last = "提交保留在" if verdict == "cleanable" else "理由"
            out += ["", f"### {r['repo']}（{len(items)}）", "", f"| 分支 | 提交 | 工作树 | {last} |", "| --- | --- | --- | --- |"]
            for i in items:
                note = i["kept_by"]["ref"].removeprefix("refs/") if verdict == "cleanable" else "；".join(
                    x["text"] + (f"（{x['detail']}）" if x.get("detail") else "") for x in i["reasons"])
                out.append(f"| {_cell(i['branch'] or '（无分支）')} | {i['sha'][:8]} | {_cell(i['worktree'] or '—')} | {_cell(note)} |")
    return "\n".join(out) + "\n"


# -- clean and restore -----------------------------------------------------------------------------


def _record_dir(sr: Path) -> Path:
    return sr / "branches" / "cleanup"


@contextmanager
def _lock(sr: Path):
    _record_dir(sr).mkdir(parents=True, exist_ok=True)
    with open(_record_dir(sr) / ".lock", "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BranchesError("another branch cleanup or restore is running") from exc
        yield


def _append(path: Path, row: dict) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def load_plan(path: Path) -> dict:
    try:
        full = json.loads(path.read_text(encoding="utf-8"))
        if full["schema"] != 1 or full["id"] != _plan_id(full["repos"], full["options"]):
            raise ValueError("its id does not match its items and options")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise BranchesError(f"cannot use plan {path}: {exc}", "usage") from exc
    return full


def _need_answer(sr: Path, full: dict, plan_path: Path, wanted: list[tuple[dict, dict]]) -> None:
    """Return only when the owner confirmed this very list and the answer was not used yet; ask otherwise."""
    if not wanted:
        raise BranchesError("the plan has nothing to clean", "usage")
    origin = {"kind": hitl.ORIGIN_RECORD, "record_kind": CLEANUP_KIND, "ref": full["id"]}
    items = [i for i in hitl.list_items(sr, status=None) if i.get("origin") == origin and not i.get("consumed")]
    item = items[-1] if items else None
    if item and item["status"] == "closed":
        hitl.mark_consumed(sr, item["id"])
        if item["close_reason"] == "answered" and item.get("answered_by"):
            if item["answer"] == CONFIRM:
                return
            raise BranchesError(f"the owner declined this cleanup ({item['id']}); nothing was removed", "declined", hitl=item["id"])
        item = None  # closed without an answer: ask again
    if item is None:
        branches, trees = sum(bool(i["branch"]) for _, i in wanted), sum(bool(i["worktree"]) for _, i in wanted)
        per_repo: dict[str, int] = {}
        for r, _ in wanted:
            per_repo[r["repo"]] = per_repo.get(r["repo"], 0) + 1
        names, shown = [f"- {r['repo']}：{i['branch'] or '（无分支）' + i['worktree']}，提交保留在 {i['kept_by']['ref'].removeprefix('refs/')}"
                        for r, i in wanted], []
        while names and sum(map(len, shown)) + len(names[0]) < 2500:  # an item's body is bounded
            shown.append(names.pop(0))
        listed = "\n".join([*shown, *([f"- 另有 {len(names)} 项，见完整清单"] if names else [])])
        item = hitl.request_hard_gate(
            sr, work_item_id=full["id"], gate="delete", hitl_type="permission_admin", origin=origin,
            choices=[CONFIRM, DECLINE],
            title=f"清理 {branches} 个分支和 {trees} 个工作树？清单编号 {full['id']}",
            body="，".join(f"{k} {v} 项" for k, v in per_repo.items()) + f"。\n完整清单：{plan_path.resolve().parent}\n"
                 "分支提交会先保存，可以恢复；被忽略的文件（如已安装的依赖）不保存。执行时逐项复核，已变化或在用的会跳过。"
                 f"最近 {full['options']['idle_days']:g} 天内有提交或切换的不清理。\n" + listed,
            payload={
                "kind": "hard_gate",
                "subtype": "cleanup_plan",
                "plan_id": full["id"],
                "branch_count": branches,
                "worktree_count": trees,
                "per_repo": per_repo,
                "idle_days": full["options"]["idle_days"],
                "items": [
                    {
                        "repo": r["repo"],
                        "branch": i["branch"] or "",
                        "worktree": i["worktree"] or "",
                        "kept_by": i["kept_by"]["ref"].removeprefix("refs/"),
                    }
                    for r, i in wanted[:30]
                ],
                "choice_effects": {
                    CONFIRM: {"label": "确认清理", "effect": "先保存提交引用再清理清单中的分支和工作树。", "reversible": False, "next": "重新执行命令时生效"},
                    DECLINE: {"label": "取消", "effect": "不清理任何分支或工作树。", "reversible": True, "next": "无"},
                },
            })
    raise BranchesError(f"the owner has not confirmed this list yet; nothing was removed. Once {item['id']} is answered, "
                        "run the same command again", "unconfirmed", hitl=item["id"], choices=item["choices"])


def clean(conf: Any, sr: Path, db: Any, lease_dir: Path | None, *, plan_path: Path, apply: str | None,
          exclude_branch=(), exclude_path=()) -> tuple[dict, list[str]]:
    """Preview, or with the plan's own id remove its cleanable items that still pass every check."""
    full = load_plan(plan_path)
    wanted = [(r, i) for r in full["repos"] for i in r["items"] if i["verdict"] == "cleanable"]
    if apply is None:
        return {"applied": False, "plan": full["id"], "would_remove": [
            {"repo": r["repo"], "branch": i["branch"], "worktree": i["worktree"]} for r, i in wanted],
            "next": f"delivery.py branches clean --plan {plan_path} --apply {full['id']}"}, []
    if apply != full["id"]:
        raise BranchesError(f"--apply {apply} is not this plan's id; read the list again before confirming it", "usage")
    kept = full["options"]
    opts = Options(conf, exclude_branch=[*kept["exclude_branch"], *(exclude_branch or ())],
                   exclude_path=[*kept["exclude_path"], *(exclude_path or ())], idle_days=kept["idle_days"])
    results: list[dict] = []
    with _lock(sr):
        _need_answer(sr, full, plan_path, wanted)
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + os.urandom(4).hex()
        record = _record_dir(sr) / f"{stamp}.jsonl"
        everything = [Path(r["common"]) for r in full["repos"] if Path(r["common"]).is_dir()]

        def look() -> tuple[Usage, dict[str, set[str]]]:
            return _look(conf, sr, db, lease_dir, opts.idle_days, everything)

        for row in full["repos"]:
            items = [i for i in row["items"] if i["verdict"] == "cleanable"]
            if not items:
                continue
            repo = {"repo": row["repo"], "common": Path(row["common"])}
            fresh, broken = {}, ""
            try:
                fresh = {(i["branch"], i["worktree"]): i for i in evaluate(repo, opts, *look())}
            except (BranchesError, OSError) as exc:
                broken = f"没有删除：{exc}"
            for item in items:
                try:  # an error must not hide what already went, nor the record that brings it back
                    done = {"result": "failed", "why": broken} if broken else _remove(
                        repo, item, fresh.get((item["branch"], item["worktree"])), look, opts, record, stamp)
                except (BranchesError, OSError) as exc:
                    done = {"result": "failed", "why": f"中途出错，结果见恢复记录：{exc}"}
                results.append({"repo": row["repo"], "branch": item["branch"], "worktree": item["worktree"], **done})
    out = {"applied": True, "plan": full["id"], "record_id": stamp, "record": str(record), "results": results,
           "counts": {k: sum(r["result"] == k for r in results) for k in ("removed", "skipped", "failed")},
           "restore": f"delivery.py branches restore {stamp}"}
    if out["counts"]["failed"]:
        raise BranchesError("some items could not be removed; nothing was forced", "partial", **out)
    return out, []


def _remove(repo: dict, item: dict, now: dict | None, look: Callable, opts: Options, record: Path,
            stamp: str) -> dict:
    common, branch, path, sha = repo["common"], item["branch"], item["worktree"], item["sha"]
    if now is None or now["sha"] != sha:
        return {"result": "skipped", "why": "分支或工作树在清单之后变过"}
    if now["verdict"] != "cleanable":
        return {"result": "skipped", "why": "；".join(r["text"] for r in now["reasons"])}
    # Once more, right before it goes: other items of this run took time. What is slow to read comes first.
    usage, links = look()
    keeper, heads = now["kept_by"]["ref"], _heads(common)
    if not _contains(common, keeper, sha):
        return {"result": "skipped", "why": "保留分支已不包含这些提交"}
    head = next((h for h in heads if h["branch"] == branch), None)
    if branch and (head is None or head["sha"] != sha):
        return {"result": "skipped", "why": "分支在清单之后变过"}
    tree = next((t for t in _worktrees(common) if (t["branch"] == branch if branch else t["path"] == path)), None)
    if (tree["path"] if tree else None) != path or (tree and (tree["head"] != sha or tree["branch"] != branch)):
        return {"result": "skipped", "why": "工作树在清单之后变过"}
    found = _blocked(repo["repo"], common, heads, _base(common), {"branch": branch, "tree": tree}, opts, usage, links)
    if found:
        return {"result": "skipped", "why": "；".join(r["text"] for r in found)}

    leaf = f"heads/{branch}" if branch else f"detached/{hashlib.sha256(path.encode()).hexdigest()[:12]}"
    saved = f"{SAVED_PREFIX}{stamp}/{leaf}"
    made = git(common, "update-ref", saved, sha, "0" * 40)
    if made.returncode != 0 or git(common, "rev-parse", saved).stdout.strip() != sha:
        return {"result": "failed", "why": f"没有删除：保存提交失败 {made.stderr.strip()[:200]}"}
    try:
        loose = _save_reflog_only(common, branch, path, stamp)
    except BranchesError as exc:
        return {"result": "failed", "why": f"没有删除：{exc}"}
    entry = {"repo": repo["repo"], "common": str(common), "branch": branch, "worktree": path, "sha": sha,
             "saved_ref": saved, "settings": _settings(common, branch) if branch else [], "reflog": loose, "kept_by": keeper}
    _append(record, {**entry, "state": "removing", "at": _iso(time.time())})

    def done(result: str, why: str = "") -> dict:
        _append(record, {**entry, "state": result, "why": why, "at": _iso(time.time())})
        return {"result": result, "saved_ref": saved, **({"why": why} if why else {})}

    if path:
        gone = git(common, "worktree", "remove", path)
        if gone.returncode != 0:
            left = _left_behind(common, path, stamp)
            return done("failed", f"{left}：{gone.stderr.strip()[:200]}")
    if branch:
        try:
            gone = _delete_branch(common, branch, keeper)
        except (BranchesError, OSError) as exc:
            return done("failed", f"{'工作树已删除，' if path else ''}分支没有删除：{exc}")
        if gone.returncode != 0:
            return done("failed", f"{'工作树已删除，' if path else ''}分支没有删除：{gone.stderr.strip()[:200]}")
    return done("removed")


def _left_behind(common: Path, path: str, stamp: str) -> str:
    """What a failed `git worktree remove` did: it still lists a worktree it refused to touch."""
    if any(t["path"] == path for t in _worktrees(common)):
        return "工作树没有删除"
    return f"工作树只删了一部分，分支还在；先把剩下的目录移走，再用 branches restore {stamp} 恢复"


def _settings(common: Path, branch: str) -> list[list[str]]:
    """All `branch.<name>.*` settings, which deleting the branch drops."""
    out, prefix = [], f"branch.{branch}."
    proc = git(common, "config", "--local", "-z", "--get-regexp", r"^branch\.")
    if proc.returncode not in (0, 1):  # 1: there are none
        raise BranchesError(f"cannot read the settings of {branch}: {proc.stderr.strip()[:200]}")
    for row in proc.stdout.split("\0"):
        key, _, value = row.partition("\n")
        if key.startswith(prefix) and "." not in key[len(prefix):]:
            out.append([key[len(prefix):], value])
    return out


def _save_reflog_only(common: Path, branch: str | None, path: str | None, stamp: str) -> list[str]:
    """Keep commits that only the reflogs of this branch and worktree still know; both logs go with them."""
    logs = [common / "logs/refs/heads" / branch] if branch else []
    if path:
        logs.append(Path(_out(path, "rev-parse", "--absolute-git-dir").strip()) / "logs/HEAD")
    seen = {x for log in logs if log.is_file() for line in log.read_text(encoding="utf-8", errors="replace").splitlines()
            for x in line.split(" ", 2)[:2] if re.fullmatch(r"[0-9a-f]{40,64}", x) and x.strip("0")}
    known = [x for x in sorted(seen) if git(common, "cat-file", "-e", x + "^{commit}").returncode == 0]
    lost = set(_out(common, "rev-list", *known, "--not", "--all").split()) & seen if known else set()
    tips = _out(common, "merge-base", "--independent", *sorted(lost)).split() if lost else []
    refs = []
    for sha in tips:
        refs.append(f"{SAVED_PREFIX}{stamp}/reflog/{sha}")
        _out(common, "update-ref", refs[-1], sha, "0" * 40)
    return refs


def _delete_branch(common: Path, branch: str, keeper: str) -> subprocess.CompletedProcess:
    """`git branch -d`, which itself refuses a branch that is not merged into HEAD. The HEAD it looks at is
    the branch that stays: a throwaway git directory that shares the repository, so no checkout changes."""
    tmp = Path(tempfile.mkdtemp(prefix="loome-branch-"))
    try:
        (tmp / "commondir").write_text(f"{common}\n", encoding="utf-8")
        (tmp / "HEAD").write_text(_out(common, "rev-parse", f"{keeper}^{{commit}}"), encoding="utf-8")
        return git(common, "branch", "-d", branch, gitdir=tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def restore(sr: Path, record_id: str, branches: list[str] | None = None) -> tuple[dict, list[str]]:
    """Bring back what a cleanup removed. An existing branch or folder is never overwritten."""
    if not RECORD_RE.match(record_id):
        raise BranchesError(f"invalid record id {record_id!r}", "usage")
    path = _record_dir(sr) / f"{record_id}.jsonl"
    if not path.is_file():
        raise BranchesError(f"no cleanup record {path}", "usage")
    rows: dict[str, dict] = {}
    broken = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
            rows[row["common"] + "\0" + row["saved_ref"]] = row
        except (ValueError, KeyError, TypeError):  # cut off by a crash; the item's earlier line still counts
            broken += 1
    chosen = [r for r in rows.values() if not branches or r["branch"] in branches]
    if not chosen:
        raise BranchesError("the record has no such branch", "usage")
    results = []
    with _lock(sr):
        for row in chosen:
            results.append({"repo": row["repo"], "branch": row["branch"], "worktree": row["worktree"], **_bring_back(row)})
    out = {"record_id": record_id, "results": results}
    if any(r["result"] == "failed" for r in results):
        raise BranchesError("some items could not be restored", "partial", **out)
    return out, [f"{broken} unreadable line(s) in {path} were skipped"] if broken else []


def _bring_back(row: dict) -> dict:
    common, branch, sha, path = Path(row["common"]), row["branch"], row["sha"], row["worktree"]
    changed = False
    if branch:
        have = git(common, "rev-parse", "-q", "--verify", f"refs/heads/{branch}").stdout.strip()
        if have and have != sha:
            return {"result": "failed", "why": f"已有同名分支，提交不同；原提交在 {row['saved_ref']}"}
        if not have:
            made = git(common, "branch", "--no-track", branch, row["saved_ref"])
            if made.returncode != 0:
                return {"result": "failed", "why": made.stderr.strip()[:200]}
            for key, value in row["settings"]:
                kept = git(common, "config", "--add", f"branch.{branch}.{key}", value)
                if kept.returncode != 0:
                    return {"result": "failed", "why": f"分支已恢复，设置 {key} 没有恢复：{kept.stderr.strip()[:200]}"}
            changed = True
    there = next((t for t in _worktrees(common) if t["path"] == path), None) if path else None
    if there and (there["branch"] != branch or there["head"] != sha):
        return {"result": "failed", "why": f"那里已有另一个工作树：{path}"}
    if path and not there:
        if os.path.lexists(path):
            return {"result": "failed", "why": f"目录已被占用：{path}"}
        made = git(common, "worktree", "add", *(() if branch else ("--detach",)), path, branch or row["saved_ref"])
        if made.returncode != 0:
            return {"result": "failed", "why": made.stderr.strip()[:200]}
        changed = True
    return {"result": "restored" if changed else "already_there"}


# -- overview ------------------------------------------------------------------------------------


def _requirement_of(repo: str, branch: str, opts: Options, placed: dict[str, str], keys: list[tuple[str, str]]) -> str | None:
    """The requirement a branch name is recorded for, else None."""
    for ref, patterns in opts.requirements.items():
        if any(_matches(repo, branch, p) or _matches(repo, branch, p + "--*") for p in patterns):
            return ref
    if branch in placed:
        return placed[branch]
    hits = {ref for key, ref in keys if store._has_token(branch, key)}
    return hits.pop() if len(hits) == 1 else None


def overview(conf: Any, sr: Path, db: Any, *, roots=None, limit: int | None = None) -> tuple[dict, list[str]]:
    """One row per requirement. Reads local refs only and says how old the remote information is."""
    opts, warnings = Options(conf), []
    entries = record_entries(sr, db)
    records: dict[str, dict] = {}
    if db is not None:
        for rec in db.q(kind="work_item", limit=0) or []:
            records[rec["id"]] = rec
    name_of = {e["id"]: e["ref"] for e in entries if e.get("id")}
    alias = {str(a): i for i, r in records.items() for a in (i, r.get("number"), r.get("full_number"), r.get("alias")) if a}

    def top(ref: str) -> str:
        """A task counts for the requirement it belongs to."""
        seen: set[str] = set()
        rid = alias.get(ref)
        while rid and rid not in seen:
            seen.add(rid)
            parent = alias.get(str((records[rid].get("data") or {}).get("parent") or ""))
            if not parent:
                return str(records[rid].get("number") or records[rid].get("alias") or ref)
            rid = parent
        return ref

    issues = store.load_issues(sr)
    placed = {b["branch"]: ref for ref, i in issues.items() for b in i["sessions"] if b.get("branch")}
    path = default_db_path(sr)
    if path.is_file():
        placed.update({r["branch"]: r["work_item_ref"] for r in RunStore(path, read_only=True).list_runs(limit=10 ** 6)
                       if r.get("branch") and r.get("work_item_ref")})
    for binding in worktree_bind.load_bindings(sr).values():
        bname = binding.get("branch")
        if not bname:
            continue
        bref = binding.get("work_item_ref")
        if bref:
            placed.setdefault(bname, bref)
    keys = [(k, e["ref"]) for e in entries for k in e.get("keys") or []]
    story_ref = {}
    for e in entries:  # a task-platform id is recorded as its short or its long form
        for text in (*(e.get("keys") or []), Path(e["workdir"]).name if e.get("workdir") else ""):
            if re.fullmatch(r"\d{7,}", str(text)):
                story_ref.setdefault(str(text)[-7:], e["ref"])

    groups: dict[str, dict[str, list[dict]]] = {}
    unknown: dict[str, int] = {}
    repos = [r for r in find_repos(_roots(conf, roots))
             if not any(fnmatch.fnmatchcase(r["repo"], p) for p in opts.count_only)]

    def stories(common: Path, base: tuple | None, sha: str) -> set[str]:
        log = git(common, "log", "--format=%B", sha, *(("--not", base[1]) if base else ("-50",)))
        return set(STORY_RE.findall(log.stdout))

    with ThreadPoolExecutor(WORKERS) as pool:
        for repo in repos:
            common, base = repo["common"], _base(repo["common"])
            heads = [h for h in _heads(common) if not _is_main_like(h["branch"]) and not h["symref"]]
            refs = [_requirement_of(repo["repo"], h["branch"], opts, placed, keys) for h in heads]
            loose = [h for h, r in zip(heads, refs) if r is None]
            found = {h["branch"]: ids for h, ids in zip(loose, pool.map(lambda h: stories(common, base, h["sha"]), loose))}
            for h, ref in zip(heads, refs):
                ids = found.get(h["branch"], set())
                if ref is None and len(ids) == 1:
                    sid = next(iter(ids))
                    ref = story_ref.get(sid[-7:]) or f"TAPD {sid}"
                if ref is None:
                    unknown[repo["repo"]] = unknown.get(repo["repo"], 0) + 1
                else:
                    groups.setdefault(top(ref), {}).setdefault(repo["repo"], []).append({**h, "common": common, "base": base})

    work: dict[str, list[dict]] = {}
    for row in store.work_rows(sr):
        work.setdefault(top(str(row.get("parent") or row["ref"])), []).append({**row, "owner": issues[row["ref"]]["work"]["owner"]})
    asked: dict[str, list[str]] = {}
    for item in hitl.list_items(sr, status="open"):
        ref = (item.get("origin") or {}).get("ref")
        if ref:
            asked.setdefault(top(str(name_of.get(ref, ref))), []).append(item["id"])

    rows = []
    for ref, by_repo in groups.items():
        rec = (records.get(alias.get(ref, "")) or {}).get("data") or {}
        mine = work.get(ref, [])
        rows.append({"requirement": ref, "title": rec.get("title"), "status": rec.get("status"),
                     "repos": [_repo_row(name, heads, opts.requirements.get(ref) or []) for name, heads in sorted(by_repo.items())],
                     "branches": sum(len(h) for h in by_repo.values()),
                     "sessions": [{"session": w["owner"], "task": w["title"]} for w in mine],
                     "waiting_on": _waiting(mine, asked.get(ref, []), rec.get("status"))})
    rows.sort(key=lambda r: (not r["sessions"], r["status"] in store.CLOSED_STATUSES, -r["branches"], r["requirement"]))
    total = len(rows)
    if limit is not None and total > limit:
        warnings.append(f"showing {limit} of {total} requirements; pass --limit {total} for all")
        rows = rows[:limit]
    sync_info = branch_sync.read_status(sr)
    return {"generated_at": _iso(time.time()), "total": total, "requirements": rows,
            "unregistered": {"branches": sum(unknown.values()), "repos": unknown},
            **({"branch_sync": sync_info} if sync_info is not None else {})}, warnings


def _repo_row(name: str, heads: list[dict], patterns: list[str]) -> dict:
    """Where the requirement's branch of one repository stands against upstream. `integration`: that branch is
    registered as the integration branch or has `<name>--*` branches; a lone branch is measured but not called that."""
    exact = [h for h in heads if any(_matches(name, h["branch"], p) for p in patterns)]
    roots = exact or [h for h in heads if not any(h["branch"].startswith(o["branch"] + "--") for o in heads)]
    common, base = heads[0]["common"], heads[0]["base"]
    out = {"repo": name, "branches": len(heads), "branch": None, "integration": False, "ahead": None, "behind": None, "pushed": None,
           "unpushed": None, "remote_at": _remote_at(common, base[0] if base else None)}
    if len(roots) != 1:
        return out
    head = roots[0]
    out.update(branch=head["branch"], integration=bool(exact) or len(heads) > 1)
    if base:
        behind, ahead = _out(common, "rev-list", "--left-right", "--count", f"{base[1]}...{head['sha']}").split()
        out.update(ahead=int(ahead), behind=int(behind))
    out["unpushed"] = int(_out(common, "rev-list", "--count", head["sha"], "--not", "--remotes").strip())
    out["pushed"] = out["unpushed"] == 0
    return out


def _waiting(work: list[dict], asked: list[str], status: str | None) -> str:
    gates = sorted({GATES["user_pause"] if w.get("paused") else GATES.get(w["gate"], w["gate"])
                    for w in work if w.get("gate") or w.get("paused")})
    if gates or asked:
        return "你：" + "、".join([*gates, *(f"回答 {h}" for h in asked[:3])])
    if work:
        return "会话进行中"
    return "已结束" if status in store.CLOSED_STATUSES else "没有登记负责的会话"
