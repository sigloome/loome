"""A user's own extensions: the person layer's add-ons (docs/decisions.md,
2026-11-28 "user extensions").

The person layer (the user's env repo, landed at ~/.loome/user/ by restore)
holds an optional manifest `extensions.json`:

    {"extensions": {
      "<name>": {"kind": "skill" | "hook" | "rule" | "connector" | "external",
                 "description": "...", "version": "...", "enabled": true,
                 "hosts": ["claude-code", "codex"],
                 "requires": {"commands": ["node"], "secrets": ["NAME"]},
                 # hook:     "event", "matcher", "run" (file in hooks/<name>/), "timeout"
                 # external: "of" (kind provided), "source": {"git", "ref", "path"}
      }}}

Content sits by kind: skills/<name>/, hooks/<name>/<run>, rules/<name>.md,
connectors.json servers.<name>; an external lives in the machine layer at
<install>/local/external/<name>/ (a git checkout the agent recovers).
Skills, rules and connectors with no manifest entry load with the defaults.

This module only reads; the `ext` command (ext_cli.py) edits the env repo.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

from .common import LOCAL_NAME, USER_NAME, LoomeError, Scope

MANIFEST = "extensions.json"
KINDS = ("skill", "hook", "rule", "connector", "external")
EXTERNAL_OF = ("skill", "rule")
ENVIRONMENT_FILE = "environment.json"  # in the install's local/, written by restore
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")  # a hook's `run`: safe inside shell quotes
GIT_RE = re.compile(r"^[A-Za-z0-9/~][A-Za-z0-9+.:/@_~-]*$")  # no spaces or shell metacharacters
ENTRY_KEYS = {"kind", "description", "version", "enabled", "hosts", "requires",
              "event", "matcher", "run", "timeout", "of", "source"}
RULE_LIMIT = 4000  # characters of personal rules put into the session context


def person_dir(root: Path) -> Path:
    return root / USER_NAME


def external_dir(root: Path, name: str) -> Path:
    return root / LOCAL_NAME / "external" / name


def load_manifest(layer: Path) -> dict:
    """The manifest's entries (validated), {} when there is none."""
    path = layer / MANIFEST
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise LoomeError(f"{MANIFEST}: {exc}") from exc
    entries = data.get("extensions") if isinstance(data, dict) else None
    if not isinstance(entries, dict):
        raise LoomeError(f'{MANIFEST}: needs an "extensions" object')
    for name, entry in entries.items():
        validate(name, entry)
    return entries


def validate(name: str, entry) -> None:
    where = f"{MANIFEST} {name!r}"
    if not NAME_RE.match(name or ""):
        raise LoomeError(f"{where}: names are lower-case letters, digits, '.', '_' or '-'")
    if not isinstance(entry, dict):
        raise LoomeError(f"{where}: must be an object")
    extra = sorted(set(entry) - ENTRY_KEYS)
    if extra:
        raise LoomeError(f"{where}: unknown keys {', '.join(extra)}")
    kind = entry.get("kind")
    if kind not in KINDS:
        raise LoomeError(f"{where}: kind must be one of {', '.join(KINDS)}")
    if not isinstance(entry.get("enabled", True), bool):
        raise LoomeError(f"{where}: enabled must be true or false")
    hosts = entry.get("hosts")
    if hosts is not None and not (isinstance(hosts, list) and all(isinstance(h, str) for h in hosts)):
        raise LoomeError(f"{where}: hosts must be a list of adapter names")
    req = entry.get("requires", {})
    if not isinstance(req, dict) or set(req) - {"commands", "secrets"} or not all(
            isinstance(v, list) and all(isinstance(x, str) for x in v) for v in req.values()):
        raise LoomeError(f"{where}: requires holds lists 'commands' and 'secrets'")
    if kind == "hook":
        from .pointers import COMMON_EVENTS
        if entry.get("event") not in COMMON_EVENTS:
            raise LoomeError(f"{where}: event must be one of {', '.join(COMMON_EVENTS)}")
        run = entry.get("run")
        if not isinstance(run, str) or not FILE_RE.match(run):
            raise LoomeError(f"{where}: run must name a file in hooks/{name}/ "
                             "(letters, digits, '.', '_' or '-')")
        timeout = entry.get("timeout", 1)
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
            raise LoomeError(f"{where}: timeout must be a positive number of seconds")
        if "matcher" in entry and not isinstance(entry["matcher"], str):
            raise LoomeError(f"{where}: matcher must be a string")
    if kind == "external":
        if entry.get("of", "skill") not in EXTERNAL_OF:
            raise LoomeError(f"{where}: of must be one of {', '.join(EXTERNAL_OF)}")
        src = entry.get("source")
        if not isinstance(src, dict) or not isinstance(src.get("git"), str) \
                or not re.fullmatch(r"[0-9a-f]{7,40}", str(src.get("ref", ""))):
            raise LoomeError(f"{where}: source needs git (URL) and ref (a commit hash)")
        if not GIT_RE.match(src["git"]):
            raise LoomeError(f"{where}: source git must be a plain URL or path "
                             "(no spaces, shell characters or leading '-')")
        if "@" in src["git"].split("//", 1)[-1].split("/", 1)[0] and src["git"].startswith("http"):
            raise LoomeError(f"{where}: no credentials in the source URL")
        sub = src.get("path", "")
        if not isinstance(sub, str) or sub.startswith(("/", "-")) or ".." in Path(sub).parts \
                or set(src) - {"git", "ref", "path"}:
            raise LoomeError(f"{where}: source path must be relative, inside the checkout")


def collect(layer: Path, root: Path | None = None) -> dict:
    """Every extension of a person layer: name -> entry with defaults filled in.

    `root` is the install root (for externals in its machine layer). Adds
    "path" (content location, may not exist) to each entry.
    """
    entries = {n: dict(e) for n, e in load_manifest(layer).items()}
    out = {}
    for name, e in entries.items():
        e.setdefault("enabled", True)
        out[name] = e
    for kind, base, suffix in (("skill", layer / "skills", ""), ("rule", layer / "rules", ".md")):
        if base.is_dir() and not base.is_symlink():
            for p in sorted(base.iterdir()):
                if p.is_symlink():
                    continue
                if kind == "skill" and not (p / "SKILL.md").is_file():
                    continue
                if kind == "rule" and (p.suffix != ".md" or not p.is_file()):
                    continue
                name = p.name[:-len(suffix)] if suffix else p.name
                if name not in out:
                    out[name] = {"kind": kind, "enabled": True}
                elif out[name]["kind"] != kind:
                    raise LoomeError(f"{MANIFEST}: {name!r} is a {out[name]['kind']}, but "
                                     f"{p.relative_to(layer)} makes it a {kind} too")
    conn = layer / "connectors.json"
    if conn.is_file():
        try:
            servers = (json.loads(conn.read_text(encoding="utf-8")) or {}).get("servers") or {}
        except ValueError:
            servers = {}  # mcp_config reports the error where connectors are used
        for name in servers:
            if name not in out:
                out[name] = {"kind": "connector", "enabled": True}
            elif out[name]["kind"] != "connector":
                raise LoomeError(f"{MANIFEST}: {name!r} is a {out[name]['kind']} and a connector")
    for name, e in out.items():
        kind = e["kind"]
        if kind == "skill":
            e["path"] = layer / "skills" / name
        elif kind == "hook":
            e["path"] = layer / "hooks" / name / e["run"]
        elif kind == "rule":
            e["path"] = layer / "rules" / f"{name}.md"
        elif kind == "external" and root is not None:
            e["path"] = external_dir(root, name) / (e["source"].get("path") or "")
    return out


# --- what applies here ---------------------------------------------------------

def environment(root: Path) -> dict:
    """What the last restore applied ({} before any restore)."""
    path = root / LOCAL_NAME / ENVIRONMENT_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def person_on(root: Path) -> bool:
    """Whether every run gets the person's extensions. "owner" (the bot) is not:
    only the runs the owner triggers get the person's skills (restore.OWNER_RUN)."""
    return (environment(root).get("extensions") or {}).get("person", True) is True


def project_deny(repo: Path | None) -> list[str]:
    """The project's user_extensions.deny (names or kind:<kind>)."""
    if repo is None:
        return []
    from . import projectcfg  # noqa: PLC0415
    found = projectcfg.project_config(repo, mapped=False)
    path = (found.config_dir if found else repo / ".loome" / "config") / "loome.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    deny = ((data or {}).get("user_extensions") or {}).get("deny") if isinstance(data, dict) else None
    return [d for d in deny if isinstance(d, str)] if isinstance(deny, list) else []


def denied(name: str, entry: dict, deny: list[str]) -> bool:
    kind = entry.get("of", "skill") if entry["kind"] == "external" else entry["kind"]
    return name in deny or f"kind:{entry['kind']}" in deny or f"kind:{kind}" in deny


def git_toplevel(cwd: str | Path | None) -> Path | None:
    try:
        proc = subprocess.run(["git", "-C", str(cwd or "."), "-c", "core.fsmonitor=false",
                               "-c", "core.hooksPath=/dev/null", "rev-parse", "--show-toplevel"],
                              capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(proc.stdout.strip()) if proc.returncode == 0 else None


def external_state(root: Path, name: str, entry: dict) -> str | None:
    """None when the external is present at its ref, else why not."""
    base = external_dir(root, name)
    if not base.is_dir():
        return "not recovered"
    try:
        head = subprocess.run(["git", "-C", str(base), "-c", "core.fsmonitor=false",
                               "-c", "core.hooksPath=/dev/null", "rev-parse", "HEAD"],
                              capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        head = ""
    if not head.startswith(entry["source"]["ref"]):
        return f"at {head[:12] or 'unknown'}, expected {entry['source']['ref']}"
    if entry.get("of", "skill") == "skill" and not (entry["path"] / "SKILL.md").is_file():
        return f"no SKILL.md at {entry['source'].get('path') or '.'}"
    if entry.get("of") == "rule" and not entry["path"].is_file():
        return f"no rule file at {entry['source'].get('path') or '.'}"
    return None


def recover_command(root: Path, name: str, entry: dict) -> str:
    dest = shlex.quote(str(external_dir(root, name)))
    src = entry["source"]
    return (f"git clone -- {shlex.quote(src['git'])} {dest} && "
            f"git -C {dest} checkout --detach {shlex.quote(src['ref'])}")


def active(scope: Scope) -> dict:
    """The enabled extensions a user install renders (none for repo installs,
    or when the environment leaves the person layer out)."""
    if scope.kind != "user" or not person_on(scope.root):
        return {}
    layer = person_dir(scope.root)
    if not layer.is_dir():
        return {}
    exts = collect(layer, scope.root)
    out = {}
    for name, e in exts.items():
        if not e["enabled"]:
            continue
        if e["kind"] == "external" and external_state(scope.root, name, e) is not None:
            continue
        out[name] = e
    return out


def for_host(entry: dict, host: str | None) -> bool:
    hosts = entry.get("hosts")
    return hosts is None or host is None or host in hosts


def hook_specs(scope: Scope) -> list[dict]:
    """The user's hooks as `hook` pointer specs, launched through `ext-hook`."""
    out = []
    for name, e in sorted(active(scope).items()):
        if e["kind"] != "hook":
            continue
        rel = f"{USER_NAME}/hooks/{name}/{e['run']}"
        spec = {"kind": "hook", "id": f"user:{name}", "event": e["event"],
                "command": (f"f=\"{{loome}}/{rel}\"; [ -f \"$f\" ] || exit 0; "
                            f"exec python3 \"{{loome}}/install/loome.py\" ext-hook {name}"),
                "declared_by": f"{USER_NAME}/{MANIFEST}", "user_hosts": e.get("hosts")}
        if e.get("matcher"):
            spec["matcher"] = e["matcher"]
        if "timeout" in e:
            spec["timeout"] = e["timeout"]
        out.append(spec)
    return out


def rule_files(root: Path, cwd: str | None, host: str | None = None) -> list[tuple[str, Path]]:
    """(name, path) of the personal rules in force at cwd: active, for this host, not denied there."""
    exts = active(Scope("user", root.parent, root))
    deny = project_deny(git_toplevel(cwd)) if cwd else []
    out = []
    for name, e in sorted(exts.items()):
        kind = e.get("of", "skill") if e["kind"] == "external" else e["kind"]
        if kind == "rule" and for_host(e, host) and not denied(name, e, deny):
            out.append((name, e["path"]))
    return out


def rules_text(root: Path, cwd: str | None, host: str | None = None) -> str | None:
    """Personal rules for the session context, minus those denied or restricted to other hosts."""
    parts, used = [], 0
    for name, path in rule_files(root, cwd, host=host):
        try:
            body = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if used + len(body) > RULE_LIMIT:
            body = f"(too long to include; read {path.as_posix()})"
        used += len(body)
        parts.append(f"### {name}\n\n{body}")
    if not parts:
        return None
    return "Personal rules (the user's own loome extensions):\n\n" + "\n\n".join(parts) + "\n"


def run_hook(root: Path, name: str, stdin: bytes) -> int:
    """Run a user hook unless it is off here (disabled, denied, or gone)."""
    exts = active(Scope("user", root.parent, root))
    e = exts.get(name)
    if e is None or e["kind"] != "hook":
        return 0
    try:
        payload = json.loads(stdin.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        payload = {}
    cwd = payload.get("cwd") if isinstance(payload, dict) else None
    if denied(name, e, project_deny(git_toplevel(cwd if isinstance(cwd, str) else None))):
        return 0
    script = e["path"]
    if not script.is_file():
        return 0
    argv = (["python3", str(script)] if script.suffix == ".py" else
            ["sh", str(script)] if script.suffix == ".sh" else [str(script)])
    # Hook state goes in the state root: restore replaces user/ wholesale.
    from .common import resolve_state_root
    state = resolve_state_root(Scope("user", root.parent, root))[0] / "ext" / name
    try:
        state.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ, LOOME_EXT_STATE=str(state))
        return subprocess.run(argv, input=stdin, cwd=script.parent, env=env,
                              timeout=e.get("timeout")).returncode
    except subprocess.TimeoutExpired:
        print(f"loome ext-hook {name}: timed out after {e['timeout']}s", flush=True)
        return 0
    except OSError as exc:
        print(f"loome ext-hook {name}: {exc}", flush=True)
        return 0


# --- checks --------------------------------------------------------------------

def check(scope: Scope, loome_skills: list[str], loome_hook_ids: list[str],
          repo: Path | None) -> tuple[list[str], list[str]]:
    """(problems, warnings) about the user's extensions, for doctor and `ext check`."""
    problems, warnings = [], []
    layer = person_dir(scope.root)
    if scope.kind != "user" or not layer.is_dir():
        return problems, warnings
    try:
        exts = collect(layer, scope.root)
    except LoomeError as exc:
        return [f"extensions: {exc}"], warnings
    taken = {Path(s).name for s in loome_skills} | set(loome_hook_ids)
    deny = project_deny(repo)
    for name, e in sorted(exts.items()):
        label = f"extension {name} ({e['kind']})"
        if name in taken:
            problems.append(f"{label}: a loome skill or hook already has this name")
        if e["kind"] in ("skill", "rule", "hook") and not e["path"].exists():
            problems.append(f"{label}: {e['path'].relative_to(layer)} is missing")
        if e["kind"] == "external" and e["enabled"]:
            why = external_state(scope.root, name, e)
            if why:
                warnings.append(f"{label}: {why}; recover with: {recover_command(scope.root, name, e)}")
        for cmd in (e.get("requires") or {}).get("commands", []):
            if e["enabled"] and shutil.which(cmd) is None:
                warnings.append(f"{label}: requires command {cmd!r}, not found on PATH")
        if repo is not None and e["enabled"]:
            if denied(name, e, deny):
                how = ("off in this project" if e["kind"] in ("hook", "rule")
                       else "still loaded by the host here; disable it or ask the project owner")
                warnings.append(f"{label}: denied by {repo.name}/.loome/config/loome.json ({how})")
            kind = e.get("of", "skill") if e["kind"] == "external" else e["kind"]
            if kind == "skill":
                for d in (".agents/skills", ".claude/skills"):
                    if (repo / d / name).exists():
                        warnings.append(f"{label}: {repo.name}/{d}/{name} has the same name; "
                                        "the host decides which one runs, so rename one")
    return problems, warnings
