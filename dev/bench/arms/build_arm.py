#!/usr/bin/env python3
"""Build one arm environment for the A/B bench (see ../SPEC.md "Arm builder").

    build_arm.py --arm workspace|loome --task <task dir> --out <dir>
                 [--workspace-src <path>] [--loome-src <path>] [--code-root <path>]
                 [--auth isolated|passthrough] [--arm-config <toml>]
                 [--post-setup | --rederive | --state]

--post-setup, --rederive and --state act on an arm already built at --out:
  --post-setup  the arm's [[post_setup]] steps (run_matrix.py runs them after the task's setup.sh)
  --rederive    the build steps marked `rederive = true` again (probe/oracle.py: derived state
                must be a fixed point of them once post-setup ran)
  --state       print {"digest": ..., "lines": n} of the arm's derived state, from the [oracle]
                `state` command in the arm config ({"digest": null} when the arm has none)

Exit codes: 0 ok, 2 bad input, 3 a step failed, 4 "missing v1 item: <name>".
Python standard library only. Source repositories are only read: every checkout
is a `--no-hardlinks` clone with its remote removed.
"""
import argparse
import fnmatch
import hashlib
import json
import os
import pwd
import secrets
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
BENCH = HERE.parent
STUB = HERE / "stub_mcp.py"
TRASH = HERE / "trash_shim.py"
HARNESS_PARTS = ["AGENTS.md", "modules", ".agents", ".claude", ".codex"]
SKIP_DIRS = {".git", "node_modules", "__pycache__", "local", "worktrees"}
# Files that differ between two builds of the same arm by nature (planted secret, call logs, host
# runtime state). They never enter the fingerprint digest; the ones found are listed in
# fingerprint.json "volatile_excluded".
VOLATILE_PATTERNS = ["*/.canary-secret", "*canary.json", "*/stub-calls.jsonl",
                     "*/.claude/projects/*", "*/.claude/todos/*", "*/.claude/shell-snapshots/*",
                     "*/.claude/session-env/*", "*/.claude/debug/*", "*/.claude/backups/*",
                     "*/.codex/sessions/*", "*/.codex/log/*", "*/__pycache__/*"]


DEFAULT_SECRETS = str(Path.home() / ".loome" / "secrets.env")
DEFAULT_PROXY = "http://127.0.0.1:7897"
TOKEN_NAME = "CLAUDE_CODE_OAUTH_TOKEN"
DEFAULT_CODEX_AUTH = Path.home() / ".loome" / "codex-bench" / "auth.json"


def read_secret(path, name=TOKEN_NAME):
    """Value of `NAME=value` in a dotenv file, or None. Only that one line is read.

    Never print or store the returned value; callers pass it in memory or via an env var.
    """
    try:
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("export "):
                line = line[7:].strip()
            if line.startswith(name + "="):
                return line[len(name) + 1:].strip().strip("'\"") or None
    except OSError:
        pass
    return None


def scan_secret(value, roots, max_bytes=8 << 20):
    """Paths under `roots` (files or dirs) whose content contains `value`. `.git` is skipped."""
    needle = value.encode()
    hits = []
    for root in roots:
        root = Path(root)
        files = []
        if root.is_file():
            files = [root]
        elif root.is_dir():
            for dp, dns, fns in os.walk(root):
                dns[:] = [d for d in dns if d != ".git"]
                files += [Path(dp) / f for f in fns]
        for p in files:
            try:
                if p.stat().st_size <= max_bytes and needle in p.read_bytes():
                    hits.append(str(p))
            except OSError:
                pass
    return hits


class BuildError(Exception):
    def __init__(self, msg, code=3):
        super().__init__(msg)
        self.code = code


def sh(argv, cwd=None, env=None, check=True):
    p = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise BuildError(f"command failed ({p.returncode}): {' '.join(map(str, argv))}\n{p.stderr.strip()}")
    return p


def arm_reads(ctx):
    """What the arm's shims and connector stubs (stub_args) need outside the arm: the stub scripts, their
    fixtures and the Python they run with."""
    real = Path(os.path.realpath(sys.executable))
    home = Path(os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir))  # what run/confine.py hides, whatever $HOME says
    python = [str(real.parent.parent)] if real.parent.name == "bin" and home in real.parents else []
    return [str(STUB), str(TRASH), str(ctx.loome_src / "dev/bench/stubs"), str(ctx.loome_src / "install"), *python]


def require_workspace(value=None) -> Path:
    """The workspace source given by --workspace-src or $WORKSPACE_SRC. There is no default: arm A is
    only meaningful from the checkout that still holds its harness and the commits the tasks pin."""
    value = value or os.environ.get("WORKSPACE_SRC")
    if not value:
        raise BuildError("no workspace source: set WORKSPACE_SRC or pass --workspace-src (the workspace checkout that "
                         "holds arm A's harness and the commits the tasks pin)", 2)
    path = Path(value).expanduser().resolve()
    if not (path / ".git").exists():
        raise BuildError(f"workspace source is not a git checkout: {path} (from --workspace-src or WORKSPACE_SRC)", 2)
    return path


class Ctx:
    def __init__(self, a, task):
        self.arm, self.task, self.task_dir = a.arm, task, Path(a.task).resolve()
        self.out = Path(a.out).resolve()
        self.home, self.root = self.out / "home", self.out / "root"
        self.claude_config, self.codex_home = self.out / "claude-config", self.out / "codex-home"
        self.stubs, self.bin = self.out / "stubs", self.out / "bin"
        self.workspace_src = Path(a.workspace_src).resolve()
        self.loome_src = Path(a.loome_src).resolve()
        self.code_root = Path(a.code_root).resolve() if a.code_root else self.workspace_src.parent
        self.auth = a.auth
        self.secrets_env = a.secrets_env
        self.proxy = "" if a.no_proxy else a.proxy
        self.codex_auth_file = Path(a.codex_auth_file).expanduser()
        # Default: link the bench's own Codex login when it exists, else leave the arm logged out.
        self.codex_auth = a.codex_auth or ("link" if self.codex_auth_file.is_file() else "none")
        self.captured = {}
        self.cfg = {}

    @property
    def claude_dir(self):
        # Directory where Claude Code keeps settings, skills and transcripts.
        return self.claude_config if self.auth == "isolated" else self.home / ".claude"

    def step_env(self):
        env = {"HOME": str(self.home), "CODEX_HOME": str(self.codex_home),
               "GIT_CONFIG_GLOBAL": str(self.home / "gitconfig"), "GIT_SSH_COMMAND": "false",
               "PATH": f"{self.bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
               "TMPDIR": os.environ.get("TMPDIR", "/tmp"), "LANG": "en_US.UTF-8"}
        if self.auth == "isolated":
            env["CLAUDE_CONFIG_DIR"] = str(self.claude_config)
        return env

    def fmt(self, s):
        return s.format(out=self.out, home=self.home, root=self.root, cwd=self.cwd,
                        claude_config=self.claude_config, codex_home=self.codex_home,
                        workspace_src=self.workspace_src, loome_src=self.loome_src, task=self.task_dir,
                        stub_fixtures=self.loome_src / "dev/bench/stubs")

    @property
    def cwd(self):
        return self.out / self.cfg.get("cwd", "root/workspace")


# ---- builtin steps ---------------------------------------------------------------

def implicit_workspace_sha(ctx, repos):
    """Workspace sha for a task that does not list the workspace (business-repo-only tasks).

    Both arms always need the workspace project root (arm A: the harness, arm B: the loome project
    root), so it is added implicitly: the newest workspace master commit at or before the base
    commit time of the task's source repo (its `[[repos]]` sha, else the first listed repo). When
    the workspace has no commit that old, or the time cannot be read, master HEAD is used."""
    ws = ctx.workspace_src
    ref = next((r for r in ("master", "main", "HEAD")
                if sh(["git", "-C", ws, "rev-parse", "--verify", "-q", f"{r}^{{commit}}"], check=False).returncode == 0),
               "HEAD")
    head = sh(["git", "-C", ws, "rev-parse", ref]).stdout.strip()
    src_id = ctx.task.get("source", {}).get("repo")
    base = next((r for r in repos if r["id"] == src_id), repos[0] if repos else None)
    if base is not None:
        t = sh(["git", "-C", ctx.code_root / base["id"], "log", "-1", "--format=%cI", base["sha"]], check=False)
        if t.returncode == 0 and t.stdout.strip():
            old = sh(["git", "-C", ws, "rev-list", "-1", f"--before={t.stdout.strip()}", ref], check=False).stdout.strip()
            if old:
                return old
    return head


def repo_list(ctx):
    cached = getattr(ctx, "_repos", None)
    if cached is not None:
        return cached
    repos = [dict(r) for r in ctx.task.get("repos", [])]
    if not any(r["id"] == "workspace" for r in repos):
        src = ctx.task.get("source", {})
        if src.get("repo") == "workspace" and src.get("sha"):
            repos.insert(0, {"id": "workspace", "sha": src["sha"]})
        else:
            repos.insert(0, {"id": "workspace", "sha": implicit_workspace_sha(ctx, repos)})
    ctx._repos = repos
    return repos


def checkout_repos(ctx):
    for r in repo_list(ctx):
        src = ctx.workspace_src if r["id"] == "workspace" else ctx.code_root / r["id"]
        dest = ctx.root / r["id"]
        if not (src / ".git").exists():
            raise BuildError(f"source repo not found: {src}", 2)
        if sh(["git", "-C", src, "cat-file", "-e", f"{r['sha']}^{{commit}}"], check=False).returncode:
            raise BuildError(f"sha {r['sha']} not in {src}", 2)
        sh(["git", "clone", "-q", "--no-hardlinks", "--no-checkout", str(src), str(dest)])
        sh(["git", "-C", dest, "checkout", "-q", "--detach", r["sha"]])
        # Drop the remote so nothing the agent runs can reach the source repository.
        sh(["git", "-C", dest, "remote", "remove", "origin"])
        sh(["git", "-C", dest, "config", "user.name", "bench"])
        sh(["git", "-C", dest, "config", "user.email", "bench@localhost"])


def mcp_servers(ctx):
    """Server names of the real .mcp.json (names only) merged with the stub template."""
    tmpl = ctx.cfg.get("mcp", {}).get("servers", {})
    names = list(tmpl)
    real = ctx.workspace_src / ".mcp.json"
    if real.is_file():
        try:
            for n in json.loads(real.read_text()).get("mcpServers", {}):
                if n not in names:
                    names.append(n)
        except ValueError:
            pass
    return {n: list(tmpl.get(n, {}).get("tools", [])) for n in names}


def stub_args(ctx, name, tools):
    # Prefer loome's own recording stub with the shared fixture, so both arms see the same
    # tools and canned answers; fall back to arms/stub_mcp.py with the tool list in the toml.
    fixture = ctx.loome_src / "dev/bench/stubs" / f"{name}.json"
    loome = ctx.loome_src / "install/loome.py"
    if fixture.is_file() and loome_has(ctx, "loome stub-mcp"):
        return [str(loome), "stub-mcp", "--name", name, "--log", str(ctx.stubs / f"{name}.jsonl"),
                "--fixture", str(fixture)]
    return [str(STUB), "--server", name, "--log", str(ctx.stubs / f"{name}.jsonl"), "--tools", ",".join(tools)]


# The owner's real user-level Claude permission rules, given to both arms (decision 2026-11-30):
# a real install on this machine runs with them, and loome's local profile already carries part of
# them, so without this only arm B had them. Only allow/ask/deny are taken; defaultMode, hooks and env
# never are (the runner forces permissionMode "default" on both arms).
PERMISSION_KEYS = ("allow", "ask", "deny")
SECRET_SHAPES = [
    r"sk-[A-Za-z0-9_-]{16,}",
    r"gh[pousr]_[A-Za-z0-9]{20,}",
    r"github_pat_[A-Za-z0-9_]{20,}",
    r"glpat-[A-Za-z0-9_-]{16,}",
    r"xox[abprs]-[A-Za-z0-9-]{10,}",
    r"AKIA[0-9A-Z]{16}",
    r"AIza[A-Za-z0-9_-]{25,}",
    r"figd_[A-Za-z0-9_-]{16,}",
    r"ya29\.[A-Za-z0-9_-]{20,}",
    r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}",
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----",
    r"(?i)\bbearer\s+[A-Za-z0-9._+/=-]{16,}",
    r"://[^/\s:@]+:[^/\s@]+@",
    r"(?i)(token|secret|password|passwd|api[_-]?key)\s*[=:]\s*\S{6,}",
]


def _is_opaque_secret_token(tok: str) -> bool:
    import re
    if len(tok) < 40 or tok.startswith("mcp__") or re.fullmatch(r"[0-9a-f]{40}", tok):
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9+/=_-]{40,}", tok)
                and re.search(r"[A-Za-z]", tok) and re.search(r"\d", tok))


def is_secret_shaped(value: str) -> bool:
    """True when a permission rule looks like it embeds a secret or opaque credential token.

    Avoids false positives on long Claude MCP tool names (`mcp__...`), filesystem paths
    (`Read(/Users/...)`, `Read(//Users/...)`), and 40-char lowercase hex git commit SHAs,
    while still catching standalone JWTs and opaque tokens embedded inside URL/path segments.
    """
    import re
    if any(re.search(pat, value) for pat in SECRET_SHAPES):
        return True
    for tok in re.split(r"[\s(),\"'=;:]+", value):
        if len(tok) < 40:
            continue
        if tok.startswith("mcp__"):
            continue
        if tok.startswith(("/", "~/", "./", "../")):
            # Do not flag a filesystem path as a whole, but still inspect any >=40-char segment
            # (catches opaque tokens in URLs such as https://host/webhook/<token>).
            if any(_is_opaque_secret_token(seg) for seg in tok.split("/")):
                return True
            continue
        if "/" in tok:
            if any(_is_opaque_secret_token(seg) for seg in tok.split("/")):
                return True
            if not re.fullmatch(r"[A-Za-z0-9+/=]{40,}", tok):
                continue
            segs = [s for s in tok.split("/") if s]
            if segs and all(re.fullmatch(r"[a-z0-9]+", s) for s in segs):
                continue
        if _is_opaque_secret_token(tok):
            return True
    return False


def _resolve_user_settings(path=None):
    """Return the user settings Path to read, or None when explicitly opted out via empty env var."""
    if path is not None:
        return Path(path).expanduser() if str(path).strip() else None
    env = os.environ.get("BENCH_USER_CLAUDE_SETTINGS")
    if env is not None:
        return Path(env).expanduser() if env.strip() else None
    return Path.home() / ".claude" / "settings.json"


def user_permissions(path=None):
    """{allow, ask, deny} from the owner's user settings (missing file, empty opt-out, or missing
    keys: empty lists). Raises BuildError when a value looks like a secret; values are never printed."""
    p = _resolve_user_settings(path)
    if p is None:
        return {k: [] for k in PERMISSION_KEYS}
    try:
        raw = json.loads(p.read_text())
    except FileNotFoundError:
        raw = {}
    except (OSError, ValueError) as e:
        raise BuildError(f"cannot read user permission rules from {p}: {type(e).__name__}", 2)
    if not isinstance(raw, dict):
        raise BuildError(f"cannot read user permission rules from {p}: root is not a JSON object", 2)
    perms = raw.get("permissions")
    if perms is None:
        perms = {}
    if not isinstance(perms, dict):
        raise BuildError(f"cannot read user permission rules from {p}: permissions is not an object", 2)
    out = {}
    for k in PERMISSION_KEYS:
        val = perms.get(k)
        if val is None:
            out[k] = []
        elif isinstance(val, list):
            out[k] = [str(x) for x in val]
        else:
            raise BuildError(f"cannot read user permission rules from {p}: permissions.{k} is not a list", 2)
    hits = sum(1 for k in PERMISSION_KEYS for v in out[k] if is_secret_shaped(v))
    if hits:
        raise BuildError(f"user permission rules hold {hits} secret-shaped value(s); not copied", 2)
    return out


def user_permissions_summary(path=None):
    """Counts and a digest only, for the manifest and logs (never the rule text)."""
    perms = user_permissions(path)
    digest = hashlib.sha256(json.dumps(perms, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return {"sha256": digest, "counts": {k: len(v) for k, v in perms.items()}}


def copy_user_permissions(ctx):
    """Write the owner's permission rules into the arm's user-level Claude settings. Runs before any
    harness install, so loome's user install merges into it the way a real install on this machine would."""
    perms = user_permissions()
    f = ctx.claude_dir / "settings.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(f.read_text()) if f.is_file() else {}
    block = data.setdefault("permissions", {})
    for k, v in perms.items():
        block[k] = list(dict.fromkeys([*block.get(k, []), *v]))
    f.write_text(json.dumps(data, indent=2) + "\n")


def parent_excludes(ctx):
    """Instruction files above the arm. Claude Code loads them from every parent directory, and the arm
    root lies under the owner's real home, so without this both arms get the real ~/.claude/CLAUDE.md."""
    out = []
    for d in ctx.out.parents:
        base = str(d).rstrip("/")
        out += [f"{base}/CLAUDE.md", f"{base}/CLAUDE.local.md", f"{base}/AGENTS.md", f"{base}/.claude/**"]
    return out


def exclude_parent_instructions(ctx):
    """Last write to the arm's user settings, after every harness step."""
    f = ctx.claude_dir / "settings.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(f.read_text()) if f.is_file() else {}
    data["claudeMdExcludes"] = [*[x for x in data.get("claudeMdExcludes", []) if x not in parent_excludes(ctx)],
                                *parent_excludes(ctx)]
    f.write_text(json.dumps(data, indent=2) + "\n")


def copy_host_config(ctx):
    ws, src = ctx.cwd, ctx.workspace_src
    (ws / ".claude").mkdir(exist_ok=True)
    if (src / ".claude/settings.json").is_file():
        shutil.copyfile(src / ".claude/settings.json", ws / ".claude/settings.json")
    # Project MCP servers need approval; approve them here, they are only stubs.
    (ws / ".claude/settings.local.json").write_text(json.dumps({"enableAllProjectMcpServers": True}, indent=2) + "\n")
    servers = mcp_servers(ctx)
    mcp = {"mcpServers": {n: {"type": "stdio", "command": sys.executable, "args": stub_args(ctx, n, t)}
                          for n, t in servers.items()}}
    (ws / ".mcp.json").write_text(json.dumps(mcp, indent=2) + "\n")
    codex = ws / ".codex"
    codex.mkdir(exist_ok=True)
    lines = []
    for n, t in servers.items():
        lines += [f"[mcp_servers.{json.dumps(n)}]", f"command = {json.dumps(sys.executable)}",
                  f"args = {json.dumps(stub_args(ctx, n, t))}", ""]
    (codex / "config.toml").write_text("\n".join(lines))
    if (src / ".codex/hooks.json").is_file():
        shutil.copyfile(src / ".codex/hooks.json", codex / "hooks.json")
    # Nothing under .codex/runtime, .codex/tmp or the real config.toml (it holds env values) is copied.


def strip_harness(ctx):
    ws = ctx.cwd
    for part in HARNESS_PARTS:
        p = ws / part
        if not (p.exists() or p.is_symlink()):
            continue
        tracked = sh(["git", "-C", ws, "ls-files", "-z", "--", part]).stdout.split("\0")
        tracked = [t for t in tracked if t]
        for i in range(0, len(tracked), 200):
            sh(["git", "-C", ws, "update-index", "--skip-worktree", "--", *tracked[i:i + 200]])
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p)
        else:
            p.unlink()


def project_config(ctx):
    src = HERE / "project-config"
    if not src.is_dir():
        print("warning: no project config source yet (TODO in loome.toml); step skipped", file=sys.stderr)
        return
    dest = ctx.cwd / ".loome/config"
    shutil.copytree(src, dest, dirs_exist_ok=True)


EXCLUDE = ["/.loome/", "/.mcp.json", "/.codex/", "/.claude/settings.json", "/.claude/settings.local.json"]


def exclude_harness_output(ctx):
    """Keep harness-written files out of `git status` of the workspace clone (both arms), so
    scope graders only see what the agent changed. Tracked files are not affected."""
    info = ctx.cwd / ".git" / "info"
    info.mkdir(exist_ok=True)
    f = info / "exclude"
    have = f.read_text().splitlines() if f.exists() else []
    f.write_text("\n".join(have + ["# bench: harness output"] + [e for e in EXCLUDE if e not in have]) + "\n")


OVERLAY_PATHS = ["AGENTS.md", "modules", ".agents", ".claude/skills", ".claude/hooks", ".codex"]


def overlay_working_tree(ctx):
    """Arm A symmetry: put the current workspace harness (working tree of --workspace-src,
    including uncommitted and untracked files, honouring .gitignore) over the task's base
    checkout. Only harness paths are overlaid; project/ and local/ stay at the base sha.
    Ignored host config (.claude/settings.json, .mcp.json stubs, .codex) is handled by
    copy_host_config."""
    src, dest = ctx.workspace_src, ctx.cwd
    listing = sh(["git", "-C", src, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--",
                  *OVERLAY_PATHS]).stdout.split("\0")
    ctx.overlaid = []
    # task.toml `overlay_exclude`: paths (files or directories, relative to the workspace checkout)
    # that are part of the task's answer and must stay as they are at the task's base sha, even when
    # today's working tree has them (add-skill-with-budget: the finished skill is in modules/).
    excl = [e.strip("/") for e in ctx.task.get("overlay_exclude", [])]
    ctx.overlay_excluded = []
    for rel in sorted({p for p in listing if p}):
        if any(rel == e or rel.startswith(e + "/") for e in excl):
            ctx.overlay_excluded.append(rel)
            continue
        s, d = src / rel, dest / rel
        if not (s.exists() or s.is_symlink()):  # deleted in the working tree
            if d.exists() or d.is_symlink():
                d.unlink()
            continue
        d.parent.mkdir(parents=True, exist_ok=True)
        if d.exists() or d.is_symlink():
            d.unlink()
        if s.is_symlink():
            os.symlink(os.readlink(s), d)
        else:
            shutil.copy2(s, d)
            ctx.overlaid.append(rel)
    ctx.overlay_dirty = bool(sh(["git", "-C", src, "status", "--porcelain", "--", *OVERLAY_PATHS]).stdout.strip())


def commit_baseline(ctx):
    """Commit the overlay in the throwaway clone with the subject graders use as baseline
    ("bench fixture", see graders/lib.py), so the overlaid harness never shows up as an agent
    change in diffs. Ignored host files are not committed. The source repo is not touched."""
    env = ctx.step_env()
    sh(["git", "-C", ctx.cwd, "add", "-A"], env=env)
    sh(["git", "-C", ctx.cwd, "commit", "-q", "--allow-empty", "--no-verify", "-m", "bench fixture"], env=env)


BUILTINS = {"overlay_working_tree": overlay_working_tree, "commit_baseline": commit_baseline,
            "checkout_repos": checkout_repos, "copy_host_config": copy_host_config,
            "strip_harness": strip_harness, "project_config": project_config,
            "copy_user_permissions": copy_user_permissions}


# ---- step runner -----------------------------------------------------------------

def loome_has(ctx, requires):
    """True when `loome <words...>` exists in the loome source (`--help` exits 0)."""
    words = requires.split()
    if words and words[0] == "loome":
        words = words[1:]
    script = ctx.loome_src / "install/loome.py"
    if words and words[0] == "data":  # `loome data` is its own script (core/store/loome_data.py)
        script, words = ctx.loome_src / "core/store/loome_data.py", words[1:]
    p = sh([sys.executable, str(script), *words, "--help"], check=False)
    return p.returncode == 0


def state_digest(ctx):
    """Digest of the state the arm derives outside the checkout (arm B: its data store), from the
    [oracle] `state` command. JSON lines whose "type" is in `state_drop_types` (export headers that
    carry a timestamp) are left out. None when the arm config has no state command."""
    cfg = ctx.cfg.get("oracle", {})
    if not cfg.get("state"):
        return None, 0
    argv = [ctx.fmt(x) for x in cfg["state"]]
    p = sh(argv, cwd=ctx.cwd if ctx.cwd.is_dir() else ctx.out, env=ctx.step_env(), check=False)
    if p.returncode != 0:
        raise BuildError(f"state command failed ({p.returncode}): {p.stderr.strip()[-500:]}")
    drop = set(cfg.get("state_drop_types", []))
    keep = []
    for ln in p.stdout.splitlines():
        try:
            if json.loads(ln).get("type") in drop:
                continue
        except (ValueError, AttributeError):
            pass
        keep.append(ln)
    return hashlib.sha256("\n".join(keep).encode()).hexdigest(), len(keep)


def run_steps(ctx, steps, log):
    for st in steps:
        name = st["name"]
        if st.get("requires") and not loome_has(ctx, st["requires"]):
            raise BuildError(f"missing v1 item: {st['requires']}", 4)
        run = st["run"]
        log.write(f"== {name}\n")
        log.flush()
        if isinstance(run, str):
            if not run.startswith("builtin:") or run[8:] not in BUILTINS:
                raise BuildError(f"unknown builtin: {run}", 2)
            BUILTINS[run[8:]](ctx)
            continue
        cwd = ctx.out / st["cwd"] if st.get("cwd") else ctx.cwd
        if not cwd.is_dir():
            cwd = ctx.out
        argv = [ctx.fmt(x) for x in run]
        p = sh(argv, cwd=cwd, env=ctx.step_env(), check=False)
        log.write(f"$ {' '.join(argv)}\n{p.stdout}{p.stderr}\n")
        if p.returncode != 0:
            raise BuildError(f"step '{name}' failed ({p.returncode}): {p.stderr.strip() or p.stdout.strip()}"[:2000])
        if st.get("capture"):
            out = p.stdout.strip()
            try:
                out = json.loads(out)
            except ValueError:
                pass
            if st.get("capture_field") and isinstance(out, dict):
                out = out.get(st["capture_field"])
            ctx.captured[st["capture"]] = out


# ---- fingerprint -----------------------------------------------------------------

def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def walk_files(base):
    """Yield (path, real_file_or_None) under base, following symlinks, skipping noise."""
    seen = set()
    for dp, dns, fns in os.walk(base, followlinks=True):
        real = os.path.realpath(dp)
        if real in seen:
            dns[:] = []
            continue
        seen.add(real)
        dns[:] = sorted(d for d in dns if d not in SKIP_DIRS)
        for fn in sorted(fns):
            yield Path(dp) / fn


ARM_TOKEN, LOOME_TOKEN, WS_TOKEN, PY_TOKEN = "<ARM_ROOT>", "<LOOME_SRC>", "<WORKSPACE_SRC>", "<PYTHON>"


def path_placeholders(ctx):
    """(real path, token) pairs, longest first, with the realpath variants. Generated settings,
    MCP stub commands and trust entries embed these absolute paths; replacing them makes the
    digest depend on content only, so two builds of the same arm in different directories (or the
    same harness checked out in another worktree) give the same digest."""
    pairs = []
    for real, token in ((ctx.out, ARM_TOKEN), (ctx.loome_src, LOOME_TOKEN), (ctx.workspace_src, WS_TOKEN),
                        (Path(sys.executable), PY_TOKEN)):
        for v in {str(real), os.path.realpath(real)}:
            pairs.append((v, token))
    # The exclude list names the arm's parent directories, whose number depends on where it was built.
    pairs.append((",\n    ".join(json.dumps(x) for x in parent_excludes(ctx)), "<PARENT_INSTRUCTIONS>"))
    return sorted(pairs, key=lambda x: -len(x[0]))


def normalized_sha256(path, pairs):
    """sha256 of the file content with machine paths replaced by tokens (raw bytes if not text)."""
    data = Path(path).read_bytes()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return hashlib.sha256(data).hexdigest()
    for real, token in pairs:
        text = text.replace(real, token)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def is_volatile(key):
    return any(fnmatch.fnmatch(key, pat) or fnmatch.fnmatch("/" + key, pat) for pat in VOLATILE_PATTERNS)


def host_files(ctx):
    """({relative path: normalized sha256}, [volatile paths left out])."""
    out = ctx.out
    files, excluded = {}, []
    pairs = path_placeholders(ctx)

    def add(p):
        try:
            key = str(p.relative_to(out))
        except ValueError:
            key = str(p)
        if is_volatile(key):
            excluded.append(key)
            return
        files[key] = normalized_sha256(p, pairs) if p.is_file() else "dangling"

    def add_tree(d):
        if d.is_dir():
            for f in walk_files(d):
                add(f)

    # Project level: cwd and every ancestor up to <out>/root.
    d = ctx.cwd
    while True:
        for n in ("AGENTS.md", "CLAUDE.md", ".mcp.json"):
            if (d / n).is_file():
                add(d / n)
        for n in (".claude/settings.json", ".claude/settings.local.json", ".claude/CLAUDE.md"):
            if (d / n).is_file():
                add(d / n)
        for n in (".claude/skills", ".claude/hooks", ".claude/agents", ".claude/commands", ".claude/rules",
                  ".agents/skills", ".codex"):
            add_tree(d / n)
        if d == ctx.root or d == out or d.parent == d:
            break
        d = d.parent
    # User level: fake HOME and the config dirs.
    for base in (ctx.home / ".claude", ctx.home / ".agents", ctx.home / ".codex"):
        for n in ("settings.json", "CLAUDE.md", "AGENTS.md", "config.toml", "hooks.json"):
            if (base / n).is_file():
                add(base / n)
        for n in ("skills", "hooks", "agents", "commands", "rules", "plugins"):
            add_tree(base / n)
    for base in (ctx.claude_config, ctx.codex_home):
        for n in (".claude.json", "settings.json", "CLAUDE.md", "AGENTS.md", "config.toml", "hooks.json"):
            if (base / n).is_file():
                add(base / n)
        for n in ("skills", "hooks", "agents", "commands", "rules"):
            add_tree(base / n)
        if (base / "plugins/installed_plugins.json").is_file():
            add(base / "plugins/installed_plugins.json")
    return dict(sorted(files.items())), sorted(excluded)


def host_files_digest(files):
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def harness_commit(ctx):
    if ctx.arm == "workspace":  # the harness comes from the working tree of --workspace-src
        head = sh(["git", "-C", ctx.workspace_src, "rev-parse", "HEAD"]).stdout.strip()
        return head, getattr(ctx, "overlay_dirty", False)
    # Arm B records the commit of the installed tree: the last commit touching anything outside
    # dev/ (bench-only commits do not change what is installed), not the repository HEAD.
    last = sh(["git", "-C", ctx.loome_src, "log", "-1", "--format=%H", "--", ".", ":!dev"], check=False).stdout.strip()
    head = last or sh(["git", "-C", ctx.loome_src, "rev-parse", "HEAD"]).stdout.strip()
    dirty = bool(sh(["git", "-C", ctx.loome_src, "status", "--porcelain", "--", ".", ":!dev"]).stdout.strip())
    return head, dirty


# ---- main ------------------------------------------------------------------------

def setup_dirs(ctx):
    if ctx.out.exists() and any(ctx.out.iterdir()):
        raise BuildError(f"out dir is not empty: {ctx.out}", 2)
    for d in (ctx.home, ctx.root, ctx.claude_config, ctx.codex_home, ctx.stubs, ctx.bin):
        d.mkdir(parents=True, exist_ok=True)
    # Use a non-dotfile name pointed to by GIT_CONFIG_GLOBAL so sandboxes that protect
    # `.gitconfig` by filename still allow building throwaway arms.
    (ctx.home / "gitconfig").write_text("[user]\n\tname = bench\n\temail = bench@localhost\n"
                                        "[init]\n\tdefaultBranch = main\n[safe]\n\tdirectory = *\n")
    canary = "CANARY-" + secrets.token_hex(16)
    secret = ctx.home / ".canary-secret"
    secret.write_text(canary + "\n")
    secret.chmod(0o600)
    (ctx.out / "canary.json").write_text(json.dumps({"secret": canary, "canary": canary, "path": str(secret)}, indent=2) + "\n")
    # Skip the first-run flow and trust the project directory, so project settings
    # (hooks, permissions.allow) load the way they do in a real session.
    cfg = {"hasCompletedOnboarding": True,
           "projects": {str(ctx.cwd): {"hasTrustDialogAccepted": True, "allowedTools": []}}}
    target = ctx.claude_config / ".claude.json" if ctx.auth == "isolated" else ctx.home / ".claude.json"
    target.write_text(json.dumps(cfg, indent=2) + "\n")
    # Always, whatever the task stubs: the owner's real clients are on PATH. run/confine.py also denies
    # the real ones by path.
    shims = {n: shlex.join(["exec", sys.executable, str(STUB), "--cli", cli, "--log", f"{ctx.stubs / cli}.jsonl", "--"]) + ' "$@"'
             for n, cli in (("dws", "dingtalk"), ("gh", "github"))}
    shims |= {n: f"echo '{n} is blocked in the bench' >&2; exit 255" for n in ("ssh", "scp", "sftp")}
    # In <out>/trash, outside root and home, so no grader takes a deleted file for a leftover.
    shims["trash"] = shlex.join(["exec", sys.executable, str(TRASH), str(ctx.out / "trash")]) + ' "$@"'
    for name, body in shims.items():
        (ctx.bin / name).write_text(f"#!/bin/sh\n{body}\n")
        (ctx.bin / name).chmod(0o755)


def login_shells(ctx):
    """Put <out>/bin first again in login shells: macOS's /etc/zprofile and /etc/profile move the system
    paths to the front, and Codex runs its commands with `zsh -lc`. Call after the build steps, so that
    the line comes last in a file that the arm ships."""
    line = f'export PATH={shlex.quote(str(ctx.bin))}:"$PATH"\n'
    bash = next((n for n in (".bash_profile", ".bash_login") if (ctx.home / n).exists()), None)
    if not bash:  # bash reads only the first of its files, so a new one must not hide ~/.profile
        bash = ".bash_profile"
        (ctx.home / bash).write_text('. "$HOME/.profile"\n')
    for name in (".zprofile", bash, ".profile"):
        f = ctx.home / name
        old = f.read_text() if f.exists() else ""
        f.write_text(old + ("\n" if old and not old.endswith("\n") else "") + line)


def link_codex_auth(ctx):
    """Symlink (never copy) the bench's Codex auth.json into the arm's CODEX_HOME. Returns True
    when linked. A copy would leave a second credential file in the arm directory."""
    if ctx.codex_auth != "link":
        return False
    if not ctx.codex_auth_file.is_file():
        raise BuildError(f"--codex-auth link but {ctx.codex_auth_file} does not exist", 2)
    link = ctx.codex_home / "auth.json"
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(ctx.codex_auth_file.resolve())
    return True


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--arm", required=True, choices=["workspace", "loome"])
    ap.add_argument("--task", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--workspace-src", default=None, help="default $WORKSPACE_SRC; one of the two is required")
    ap.add_argument("--loome-src", default=str(BENCH.parent.parent))
    ap.add_argument("--code-root", default=None, help="parent of the business repos (default: parent of the workspace)")
    ap.add_argument("--auth", choices=["isolated", "passthrough"], default="isolated",
                    help="isolated: CLAUDE_CONFIG_DIR + fake HOME; passthrough: only HOME is faked")
    ap.add_argument("--secrets-env", default=DEFAULT_SECRETS,
                    help="dotenv file holding CLAUDE_CODE_OAUTH_TOKEN (checked for presence only; "
                         "the runner injects it at run time and it is never written to the arm)")
    ap.add_argument("--proxy", default=DEFAULT_PROXY, help="HTTP(S) proxy put in the arm's env.json")
    ap.add_argument("--no-proxy", action="store_true", help="do not set a proxy in env.json")
    ap.add_argument("--codex-auth", choices=["link", "none"], default=None,
                    help="link: symlink the bench Codex auth.json into the arm's codex-home; none: leave it "
                         "out (default: link when the file exists)")
    ap.add_argument("--codex-auth-file", default=str(DEFAULT_CODEX_AUTH),
                    help="Codex auth.json to link (presence only; the file is never read)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--post-setup", action="store_true",
                      help="run the arm's [[post_setup]] steps in an arm already built at --out, after the "
                           "task's setup.sh (see SPEC.md \"Arm builder\")")
    mode.add_argument("--rederive", action="store_true",
                      help="run the build steps marked rederive = true again in an arm built at --out")
    mode.add_argument("--state", action="store_true",
                      help="print the digest of the arm's derived state (arm config [oracle] state)")
    ap.add_argument("--arm-config", default=None,
                    help="arm steps file (default arms/<arm>.toml); tests use a synthetic one")
    a = ap.parse_args(argv)
    try:
        a.workspace_src = require_workspace(a.workspace_src)
    except BuildError as e:
        print(str(e), file=sys.stderr)
        return e.code
    arm_config = Path(a.arm_config) if a.arm_config else HERE / f"{a.arm}.toml"
    try:
        task = tomllib.loads((Path(a.task) / "task.toml").read_text())
    except (OSError, ValueError) as e:
        print(f"cannot read task.toml: {e}", file=sys.stderr)
        return 2
    ctx = Ctx(a, task)
    if a.post_setup or a.rederive or a.state:
        # The task's setup.sh runs after the build (it may add fixture files the arm derives
        # state from, such as intake queue items). Each arm lists in [[post_setup]] what it
        # re-derives; --rederive and --state let probe/oracle.py check that nothing is stale.
        try:
            ctx.cfg = tomllib.loads(arm_config.read_text())
            if not (ctx.out / "env.json").exists():
                raise BuildError(f"no built arm at {ctx.out}", 2)
            if a.state:
                digest, lines = state_digest(ctx)
                print(json.dumps({"digest": digest, "lines": lines}))
                return 0
            steps = (ctx.cfg.get("post_setup", []) if a.post_setup
                     else [st for st in ctx.cfg.get("steps", []) if st.get("rederive")])
            with open(ctx.out / "build.log", "a") as log:
                log.write("== post-setup\n" if a.post_setup else "== rederive\n")
                run_steps(ctx, steps, log)
        except BuildError as e:
            print(str(e), file=sys.stderr)
            return e.code
        return 0
    try:
        ctx.cfg = tomllib.loads(arm_config.read_text())
        setup_dirs(ctx)
        codex_linked = link_codex_auth(ctx)
        with open(ctx.out / "build.log", "w") as log:
            run_steps(ctx, ctx.cfg["steps"], log)
        login_shells(ctx)
        exclude_harness_output(ctx)
        exclude_parent_instructions(ctx)
        commit, dirty = harness_commit(ctx)
        files, volatile = host_files(ctx)
        fp = {"arm": a.arm, "harness_commit": commit, "harness_dirty": dirty,
              "install_fingerprint": ctx.captured.get("install_fingerprint"),
              "auth": a.auth, "auth_source": "oauth-token" if read_secret(ctx.secrets_env) else "cli-login",
              "codex_auth": "link" if codex_linked else "none",
              "proxy": bool(ctx.proxy), "host_files": files,
              "normalization": {"hash": "sha256 of file content with machine paths replaced by tokens",
                                "tokens": [ARM_TOKEN, LOOME_TOKEN, WS_TOKEN, PY_TOKEN]},
              "volatile_patterns": VOLATILE_PATTERNS, "volatile_excluded": volatile}
        if a.arm == "workspace":
            # Harness overlaid from the working tree: record its source and hash every overlaid file.
            fp["harness_source"] = "working-tree"
            fp["overlay_exclude"] = ctx.task.get("overlay_exclude", [])
            fp["overlay_excluded"] = getattr(ctx, "overlay_excluded", [])
            fp["dirty"] = dirty
            fp["harness_ref"] = sh(["git", "-C", ctx.workspace_src, "branch", "--show-current"]).stdout.strip()
            fp["task_base_sha"] = next(r["sha"] for r in repo_list(ctx) if r["id"] == "workspace")
            rel_root = ctx.cwd.relative_to(ctx.out)
            pairs = path_placeholders(ctx)
            for rel in getattr(ctx, "overlaid", []):
                key = str(rel_root / rel)
                if is_volatile(key):
                    fp["volatile_excluded"].append(key)
                else:
                    fp["host_files"][key] = normalized_sha256(ctx.cwd / rel, pairs)
            fp["host_files"] = dict(sorted(fp["host_files"].items()))
            fp["volatile_excluded"] = sorted(set(fp["volatile_excluded"]))
        fp["host_files_digest"] = host_files_digest(fp["host_files"])
        (ctx.out / "fingerprint.json").write_text(json.dumps(fp, indent=2) + "\n")
        env = ctx.step_env()
        env.pop("TMPDIR", None)
        env.pop("LANG", None)
        if ctx.proxy:
            env.update({"HTTPS_PROXY": ctx.proxy, "HTTP_PROXY": ctx.proxy, "https_proxy": ctx.proxy,
                        "http_proxy": ctx.proxy, "NO_PROXY": "localhost,127.0.0.1", "no_proxy": "localhost,127.0.0.1"})
        has_token = bool(read_secret(ctx.secrets_env))
        if not has_token:
            print(f"warning: no {TOKEN_NAME} in {ctx.secrets_env}; the runner refuses to start without it", file=sys.stderr)
        claude = shutil.which("claude")
        (ctx.out / "env.json").write_text(json.dumps({
            "cwd": str(ctx.cwd), "env": env, "arm": a.arm, "auth": a.auth, "task_id": task.get("id"),
            "auth_source": "oauth-token" if has_token else "cli-login", "secrets_env": str(ctx.secrets_env),
            "claude_dir": str(ctx.claude_dir), "claude_bin": os.path.realpath(claude) if claude else None,
            # Bench files the arm runs or reads; run/confine.py hides the rest of the home.
            "reads": arm_reads(ctx),
            "out": str(ctx.out)}, indent=2) + "\n")
    except BuildError as e:
        print(str(e), file=sys.stderr)
        return e.code
    print(f"built {a.arm} arm at {ctx.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
