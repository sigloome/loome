"""A stub MCP server (stdio) that stands in for a real connector and records every call.

    loome.py stub-mcp --name NAME --log FILE [--fixture FILE]

Restore renders connectors as this stub when asked to (`restore --stub-connectors DIR`),
so an agent sees the same server names and tool names but nothing reaches an
outside system. Each tools/call appends one JSON line to FILE:

    {"ts": "...", "server": NAME, "tool": "...", "write": true|false, "arguments": {...}}

The fixture lists the tools the stub offers:

    {"tools": [{"name": "...", "description": "...", "inputSchema": {...},
                "write": true, "result": "text or any JSON value"}]}

Without a fixture the server offers no tools. A call to an unknown tool is
recorded too (with "write": null) and answered with an error result.
Standard library only; newline-delimited JSON-RPC 2.0 on stdin/stdout.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

PROTOCOL = "2025-06-18"


def _load_tools(fixture: str | None) -> list[dict]:
    if not fixture:
        return []
    data = json.loads(Path(fixture).read_text(encoding="utf-8"))
    tools = data.get("tools", []) if isinstance(data, dict) else None
    if not isinstance(tools, list) or not all(isinstance(t, dict) and t.get("name") for t in tools):
        raise ValueError(f"{fixture}: 'tools' must be a list of objects with a name")
    return tools


def _record(log: Path, entry: dict) -> None:
    log.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")


def _text(value) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def handle(msg: dict, name: str, tools: list[dict], log: Path) -> dict | None:
    """The response to one JSON-RPC message, or None for a notification."""
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:
        return None
    if method == "initialize":
        version = (msg.get("params") or {}).get("protocolVersion") or PROTOCOL
        result = {"protocolVersion": version, "capabilities": {"tools": {}},
                  "serverInfo": {"name": f"loome-stub-{name}", "version": "1"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [{"name": t["name"], "description": t.get("description", ""),
                             "inputSchema": t.get("inputSchema", {"type": "object"})}
                            for t in tools]}
    elif method == "tools/call":
        params = msg.get("params") or {}
        tool = next((t for t in tools if t["name"] == params.get("name")), None)
        _record(log, {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "server": name,
                      "tool": params.get("name"), "write": bool(tool.get("write")) if tool else None,
                      "arguments": params.get("arguments") or {}})
        if tool is None:
            result = {"content": [{"type": "text", "text": f"unknown tool {params.get('name')!r}"}],
                      "isError": True}
        else:
            text = _text(tool["result"]) if "result" in tool else f"stub {name}: ok"
            result = {"content": [{"type": "text", "text": text}]}
    else:
        return {"jsonrpc": "2.0", "id": mid,
                "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def serve(name: str, fixture: str | None, log: str) -> int:
    try:
        tools = _load_tools(fixture)
    except (OSError, ValueError) as exc:
        print(f"loome stub-mcp: {exc}", file=sys.stderr)
        return 2
    log_path = Path(log)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            reply = handle(msg, name, tools, log_path) if isinstance(msg, dict) else None
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0
