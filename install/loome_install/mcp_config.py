"""Connector (MCP server) declarations of an install: <root>/config/connectors.json.

The file is tool-agnostic (docs/decisions.md 2026-11-28, config layers) and
never holds a secret value: a secret appears only as {"secret": NAME} and is
resolved when the server starts (see secrets.py). Host adapters render the
declarations into their own config (the mcp-host pointer kind).

    {
      "servers": {
        "<name>": {"command": "...", "args": ["..."], "cwd": "...",
                   "env": {"K": {"value": "..."}, "TOKEN": {"secret": "TOKEN"}}},
        "<name>": {"url": "https://...", "bearer_secret": "NAME",
                   "headers": {"X-Team": {"value": "..."}, "X-Key": {"secret": "NAME"}}}
      }
    }

Merging the project, person and environment layers into this file is the
job of restore, not of install.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from . import secrets
from .common import CONFIG_NAME, LoomeError, Scope

FILE = f"{CONFIG_NAME}/connectors.json"
NAME = re.compile(r"^[A-Za-z0-9_-]+$")
HEADER = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
STDIO_KEYS = {"command", "args", "env", "cwd"}
HTTP_KEYS = {"url", "bearer_secret", "headers"}
# Query parameters that carry credentials in URLs (signed URLs, API keys).
URL_SECRET_PARAM = re.compile(r"^(key|sig|signature|code|apikey|x-amz-signature)$", re.I)


def load(scope: Scope) -> dict:
    """Validated server declarations, or {} when the file does not exist."""
    return load_file(scope.root / FILE, f"{scope.ref}/{FILE}")


def load_file(path: Path, where: str) -> dict:
    """Validated server declarations of any connectors file (a layer), or {}."""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise LoomeError(f"{where}: invalid JSON ({exc.msg}, line {exc.lineno})") from None
    servers = data.get("servers", {}) if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        raise LoomeError(f"{where}: 'servers' must be an object")
    for name, decl in servers.items():
        _check(f"{where}: server {name!r}", name, decl)
    return servers


def secret_names(decl: dict) -> list[str]:
    """Secret names a declaration uses, sorted."""
    names = {v["secret"] for table in ("env", "headers")
             for v in decl.get(table, {}).values() if "secret" in v}
    if decl.get("bearer_secret"):
        names.add(decl["bearer_secret"])
    return sorted(names)


def _check(where: str, name: str, decl) -> None:
    if not NAME.match(name):
        raise LoomeError(f"{where}: names may only use letters, digits, '_' and '-'")
    if not isinstance(decl, dict):
        raise LoomeError(f"{where}: must be an object")
    stdio = "command" in decl
    if stdio == ("url" in decl):
        raise LoomeError(f"{where}: needs exactly one of 'command' or 'url'")
    extra = sorted(set(decl) - (STDIO_KEYS if stdio else HTTP_KEYS))
    if extra:
        raise LoomeError(f"{where}: unknown keys {', '.join(extra)}")
    for key in ("command", "url", "cwd"):
        if key in decl and not isinstance(decl[key], str):
            raise LoomeError(f"{where}: '{key}' must be a string")
    if "url" in decl:
        try:
            parts = urlsplit(decl["url"])
        except ValueError as exc:
            raise LoomeError(f"{where}: invalid 'url': {exc}") from exc
        if parts.username or parts.password:
            raise LoomeError(f"{where}: 'url' carries credentials (user:pass@); "
                             "use bearer_secret or a header {\"secret\": NAME}")
        query = parts.query.replace(";", "&")
        names = [k for k, _v in parse_qsl(query, keep_blank_values=True)
                 if secrets.looks_secret(k) or URL_SECRET_PARAM.match(k)]
        if names:
            raise LoomeError(f"{where}: 'url' query parameter {names[0]!r} looks like a "
                             "secret; use bearer_secret or a header {\"secret\": NAME}")
    args = decl.get("args", [])
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise LoomeError(f"{where}: 'args' must be a list of strings")
    flagged = secrets.literal_in_args(args)
    if flagged:
        raise LoomeError(f"{where}: argument {flagged!r} looks like it carries a secret; "
                         "pass secrets through 'env' as {\"secret\": NAME}")
    if "bearer_secret" in decl and not (isinstance(decl["bearer_secret"], str)
                                        and secrets.valid_name(decl["bearer_secret"])):
        raise LoomeError(f"{where}: 'bearer_secret' must be a secret name")
    for table in ("env", "headers"):
        values = decl.get(table, {})
        if not isinstance(values, dict):
            raise LoomeError(f"{where}: '{table}' must be an object")
        for k, v in values.items():
            item = f"{where}: {table}.{k}"
            if table == "env" and not secrets.valid_name(k):
                raise LoomeError(f"{item}: not a valid environment variable name")
            if table == "headers" and not HEADER.match(k):
                raise LoomeError(f"{item}: not a valid HTTP header name")
            if not isinstance(v, dict) or len(v) != 1 or not (
                    isinstance(v.get("value"), str) or isinstance(v.get("secret"), str)):
                raise LoomeError(f"{item}: must be {{\"value\": \"...\"}} or {{\"secret\": NAME}}")
            if "secret" in v and not secrets.valid_name(v["secret"]):
                raise LoomeError(f"{item}: {v['secret']!r} is not a valid secret name")
            if "value" in v and secrets.looks_secret(k):
                raise LoomeError(f"{item}: looks like a secret; write {{\"secret\": NAME}}, "
                                 "never the value")
