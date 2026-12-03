"""Permission policy: which commands and connector tools run without asking.

The policy is host-neutral; each adapter's render_permissions() turns it into
its host's rules (see the `permissions-host` pointer kind). Shape:

    {"commands": {"allow": [["git", "status"], ...], "ask": [...], "deny": [...]},
     "tools":    {"allow": [["<server>", "<tool>"], ...], "ask": [...], "deny": [...]},
     "files":    {"allow": [["edit", "**"]], "ask": [["edit", ".loome/**"]], "deny": [...]}}

A command entry is a word prefix: ["git", "status"] covers `git status` with
any arguments. A tool entry names one tool of one MCP server. `{loome}` in a
word expands to the install root as the host's shell sees it. A files entry is
["edit", <pattern>]: editing or writing files matching a gitignore-style
pattern relative to the session's project directory (never absolute, no `..`).
A host whose sandbox already lets edits inside the project through renders none.

Layers, merged in this order (lists are concatenated, duplicates dropped):
  1. loome's own: `permissions.json` in any installed package (core/ holds the
     tool-neutral defaults; an adapter may add rules for its own tools);
  2. the environment (user scope only): the `permissions` of the profile the
     last `loome restore --env` applied, recorded in local/environment.json.
     Broad rules (any interpreter, network clients) come in here from the
     person's environments/local.json (the env repo, not loome), because only
     an environment profile may loosen the security posture;
  3. the install's own config/permissions.json: for a repo install that is the
     project layer (committed), for the user install the person's additions.
Host rule order decides conflicts (deny, then ask, then allow), so a layer
can tighten with ask/deny but an allow never overrides another layer's deny.
"""

from __future__ import annotations

import json
from pathlib import Path

from . import extensions
from .common import CONFIG_NAME, INSTALLED_GROUPS, LoomeError, Scope

POLICY_FILE = "permissions.json"
DECISIONS = ("allow", "ask", "deny")
SECTIONS = ("commands", "tools", "files")
FILE_VERBS = ("edit",)
LOOSEN_ENV = "local"  # the one environment that may loosen (posture.LOOSEN_ENV)
ENV_DIR = Path("core") / "environments"


def empty() -> dict:
    return {s: {d: [] for d in DECISIONS} for s in SECTIONS}


def check(data, where: str) -> dict:
    """A validated policy (missing parts filled in); raises LoomeError."""
    if not isinstance(data, dict):
        raise LoomeError(f"{where}: a permission policy must be an object")
    unknown = set(data) - set(SECTIONS) - {"description", "generated_by"}
    if unknown:
        raise LoomeError(f"{where}: unknown keys {', '.join(sorted(unknown))}")
    out = empty()
    for section in SECTIONS:
        part = data.get(section, {})
        if not isinstance(part, dict) or set(part) - set(DECISIONS):
            raise LoomeError(f"{where}: '{section}' must be an object with allow/ask/deny lists")
        for decision in DECISIONS:
            entries = part.get(decision, [])
            if not isinstance(entries, list):
                raise LoomeError(f"{where}: {section}.{decision} must be a list")
            for entry in entries:
                if section == "files":
                    out[section][decision].append(_file_entry(entry, f"{where}: files.{decision}"))
                    continue
                ok = (isinstance(entry, list) and entry
                      and all(isinstance(w, str) and w and w.strip() == w
                              and not any(c in w for c in " \t\n*()\"\\") for w in entry))
                if not ok or (section == "tools" and len(entry) != 2):
                    shape = "[server, tool]" if section == "tools" else "a list of words"
                    raise LoomeError(f"{where}: {section}.{decision} entry {entry!r} must be "
                                     f"{shape} (no spaces, quotes, parentheses or *)")
                out[section][decision].append(list(entry))
    return out


def _file_entry(entry, where: str) -> list:
    ok = (isinstance(entry, list) and len(entry) == 2 and entry[0] in FILE_VERBS
          and isinstance(entry[1], str) and entry[1] and entry[1].strip() == entry[1]
          and not entry[1].startswith(("/", "~", "./", "!")) and ".." not in entry[1].split("/")
          and not any(c in entry[1] for c in " \t\n()\"\\{}"))
    if not ok:
        raise LoomeError(f"{where} entry {entry!r} must be [\"edit\", <pattern relative to the "
                         "project>] (no leading /, ~ or !, no .., spaces, quotes, parentheses "
                         "or braces)")
    return list(entry)


def merge(*policies: dict) -> dict:
    out = empty()
    for pol in policies:
        for section in SECTIONS:
            for decision in DECISIONS:
                for entry in pol[section][decision]:
                    if entry not in out[section][decision]:
                        out[section][decision].append(entry)
    return out


def _load(path: Path, where: str) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise LoomeError(f"{where}: invalid JSON ({exc})") from None
    return check(data, where)


def package_policies(tree: Path) -> list[dict]:
    """loome's own layer: every installed package's permissions.json, in path order."""
    out = []
    for group in INSTALLED_GROUPS:
        base = tree / group
        if base.is_dir():
            for path in sorted(base.rglob(POLICY_FILE)):
                rel = path.relative_to(tree)
                if ENV_DIR in rel.parents or "config" in rel.parts or "tests" in rel.parts:
                    continue
                out.append(_load(path, rel.as_posix()))
    return out


def environment_policy(scope: Scope) -> dict:
    """The permissions of the environment the last restore applied (user scope)."""
    if scope.kind != "user":
        return empty()
    env = extensions.environment(scope.root)
    data = env.get("permissions")
    policy = check(data, "local/environment.json permissions") if data else empty()
    if env.get("env") != LOOSEN_ENV:
        # A hand-edited record never lets another environment edit project files unasked.
        policy["files"]["allow"] = []
    return policy


def config_policy(scope: Scope, config_dir: Path | None = None) -> dict:
    """The project layer's permissions.json; `config_dir` is where projectcfg found the config."""
    path = (config_dir or scope.root / CONFIG_NAME) / POLICY_FILE
    return _load(path, f"{CONFIG_NAME}/{POLICY_FILE}") if path.is_file() else empty()


def load(tree: Path, scope: Scope) -> dict:
    """The merged policy tree renders for scope."""
    return merge(*package_policies(tree), environment_policy(scope), config_policy(scope))
