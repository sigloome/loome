"""Secret delivery at start-up: resolvers and the launch helpers host configs call.

Host config files written by loome hold secret names only, never values
(docs/decisions.md 2026-11-28). A value is looked up when the program that
needs it starts, and only that program gets it:

    loome.py secret-exec [NAME ...] [--env VAR=NAME ...] -- COMMAND [ARGS...]
        sets VAR (or NAME itself) to the secret's value, then execs COMMAND.
    loome.py secret-headers [--bearer NAME] [--header Header=NAME ...]
        prints the headers as one JSON object, for hosts that ask a command
        for HTTP headers. Headers whose secret cannot be found are left out
        and named on stderr.

Resolvers are pluggable and tried in order; the first that knows a name wins.
They are listed in the install's config/loome.json:

    {"secrets": {"resolvers": ["dotenv", "env", {"command": ["my-store", "get"]}]}}

  "dotenv"                 ~/.loome/secrets.env (KEY=VALUE lines, mode 0600);
                           {"dotenv": "<path>"} for another file
  "env"                    the process environment (a fallback: hosts may pass
                           only part of their environment to these helpers)
  {"command": [argv...]}   runs argv + [NAME]; exit 0 and stdout (without the
                           trailing newline) is the value, anything else means
                           "unknown here" (e.g. a Keychain or 1Password CLI)

Default: ["dotenv", "env"]. Values are never printed, logged or written.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SECRET_KEY = re.compile(
    r"TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|ACCESS_?KEY|PRIVATE|CREDENTIAL|COOKIE|AUTH|"
    r"BEARER|SESSION|(^|_)PAT($|_)", re.IGNORECASE)
# The flag itself or its last word: --token, --api-key, --figma-api-key, --gitlab-token.
_SECRET_FLAG = re.compile(r"^--?([a-z0-9]+[-_])*(token|api[-_]?key|access[-_]?key|password|passwd|"
                          r"secret|auth|bearer|pat|cookie)$", re.IGNORECASE)
DEFAULT_RESOLVERS = ["dotenv", "env"]
DEFAULT_DOTENV = "~/.loome/secrets.env"
COMMAND_TIMEOUT = 10


def valid_name(name: str) -> bool:
    return bool(_NAME.match(name))


def secret_flag(flag: str) -> bool:
    """A command-line flag that takes a credential (--token, --api-key, --figma-api-key)."""
    return bool(_SECRET_FLAG.match(flag))


def looks_secret(key: str) -> bool:
    return bool(_SECRET_KEY.search(key.replace("-", "_")))


def literal_in_args(args: list[str]) -> str | None:
    """A secret-looking flag given a literal value (`--token x`, `--token=x`), if any."""
    for i, arg in enumerate(args):
        flag, eq, value = arg.partition("=")
        if _SECRET_FLAG.match(flag) and (value if eq else i + 1 < len(args)):
            return flag
    return None


# --- resolvers --------------------------------------------------------------


class SecretError(Exception):
    """A resolver is misconfigured or unsafe; the message names no value."""


def _dotenv_resolver(path: Path):
    values: dict[str, str] | None = None

    def load() -> dict[str, str]:
        if not path.is_file():
            return {}
        mode = path.stat().st_mode
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise SecretError(f"{path} is readable by others; run: chmod 600 {path}")
        out = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].lstrip()
            key, eq, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if not eq or not valid_name(key):
                continue
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            out[key] = value
        return out

    def resolve(name: str) -> str | None:
        nonlocal values
        if values is None:
            values = load()
        return values.get(name)
    return resolve


def _env_resolver(name: str) -> str | None:
    return os.environ.get(name)


def _command_resolver(argv: list[str]):
    def resolve(name: str) -> str | None:
        try:
            # stdin must not be shared: it carries the MCP protocol.
            proc = subprocess.run([*argv, name], capture_output=True, text=True,
                                  stdin=subprocess.DEVNULL, timeout=COMMAND_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0:
            return None
        return proc.stdout[:-1] if proc.stdout.endswith("\n") else proc.stdout
    return resolve


def resolver_chain(root: Path):
    """lookup(name) -> value or None, from the resolvers in root/config/loome.json."""
    specs = DEFAULT_RESOLVERS
    cfg = root / "config" / "loome.json"
    if cfg.is_file():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
        except ValueError:
            raise SecretError(f"{cfg} is not valid JSON") from None
        configured = (data.get("secrets") or {}).get("resolvers") if isinstance(data, dict) else None
        if isinstance(configured, list) and configured:
            specs = configured
    chain = []
    for spec in specs:
        if spec == "dotenv":
            chain.append(_dotenv_resolver(Path(DEFAULT_DOTENV).expanduser()))
        elif isinstance(spec, dict) and isinstance(spec.get("dotenv"), str):
            chain.append(_dotenv_resolver(Path(spec["dotenv"]).expanduser()))
        elif spec == "env":
            chain.append(_env_resolver)
        elif isinstance(spec, dict) and isinstance(spec.get("command"), list) and spec["command"]:
            chain.append(_command_resolver([str(a) for a in spec["command"]]))
        else:
            raise SecretError(f"unknown secret resolver {spec!r} in {cfg}")
    cache: dict[str, str | None] = {}

    def lookup(name: str) -> str | None:
        if name not in cache:
            cache[name] = next((v for v in (r(name) for r in chain) if v is not None), None)
        return cache[name]
    return lookup


# --- commands ---------------------------------------------------------------


def _pairs(items: list[str], what: str) -> list[tuple[str, str]]:
    out = []
    for item in items:
        key, eq, name = item.partition("=")
        if not eq or not key or not valid_name(name):
            raise SecretError(f"{what} {item!r} must look like KEY=SECRET_NAME")
        out.append((key, name))
    return out


def secret_exec(root: Path, names: list[str], env_items: list[str], command: list[str],
                cwd: str | None = None) -> int:
    """Put the named secrets into the environment, then replace this process with command."""
    if not command:
        print("loome secret-exec: no command given after --", file=sys.stderr)
        return 2
    try:
        bad = [n for n in names if not valid_name(n)]
        if bad:
            raise SecretError(f"invalid secret name(s): {', '.join(bad)}")
        wanted = [(n, n) for n in names] + _pairs(env_items, "--env")
        lookup = resolver_chain(root)
        env = dict(os.environ)
        missing = []
        for var, name in wanted:
            value = lookup(name)
            if value is None:
                missing.append(name)
            else:
                env[var] = value
    except SecretError as exc:
        print(f"loome secret-exec: {exc}", file=sys.stderr)
        return 2
    if missing:
        print(f"loome secret-exec: secret(s) not found: {', '.join(sorted(set(missing)))}. "
              "Add them to ~/.loome/secrets.env or another configured resolver.",
              file=sys.stderr)
        return 2
    try:
        if cwd:
            os.chdir(os.path.expanduser(cwd))
        os.execvpe(command[0], command, env)
    except OSError as exc:
        print(f"loome secret-exec: cannot run {command[0]}: {exc.strerror}", file=sys.stderr)
        return 127
    return 0  # not reached


def secret_headers(root: Path, bearer: list[str], header_items: list[str]) -> int:
    """Print the headers whose secrets are found, as a JSON object."""
    try:
        wanted = [("Authorization", n, "Bearer ") for n in bearer]
        wanted += [(h, n, "") for h, n in _pairs(header_items, "--header")]
        bad = [n for _h, n, _p in wanted if not valid_name(n)]
        if bad:
            raise SecretError(f"invalid secret name(s): {', '.join(bad)}")
        lookup = resolver_chain(root)
        out, missing = {}, []
        for header, name, prefix in wanted:
            value = lookup(name)
            if value is None:
                missing.append(f"{header} ({name})")
            else:
                out[header] = prefix + value
    except SecretError as exc:
        print(f"loome secret-headers: {exc}", file=sys.stderr)
        return 2
    if missing:
        print("loome secret-headers: left out, secret not found: " + "; ".join(missing),
              file=sys.stderr)
    print(json.dumps(out))
    return 0
