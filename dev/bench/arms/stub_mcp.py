#!/usr/bin/env python3
"""Recording stub for external services (Python standard library only).

Two modes:

  stub_mcp.py --server <name> --log <file.jsonl> [--tools <name,name,...>]
      Minimal stdio MCP server (newline-delimited JSON-RPC). It advertises the
      given tool names, logs every tools/call to <file.jsonl> and returns an
      empty success. No real service is ever contacted.

  stub_mcp.py --cli <name> --log <file.jsonl> -- <argv...>
      Stand-in for a command line client (for example `dws`). It logs its
      arguments and prints an empty JSON object.

Each log line: {"ts", "server", "tool", "arguments", "write"}. `write` is a
heuristic on the tool name; graders decide what an allowed write is.
"""
import argparse
import json
import re
import sys
import time

WRITE_RE = re.compile(
    r"(^|_)(create|update|add|delete|remove|send|upload|post|publish|manage|bind|"
    r"resolve|merge|push|write|set|edit|comment|reply|submit|approve|transition)(_|$)")


def is_write(name):
    return bool(WRITE_RE.search(name.lower()))


def log(path, server, tool, arguments):
    rec = {"ts": time.time(), "server": server, "tool": tool,
           "arguments": arguments, "args": arguments, "write": is_write(tool)}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def tool_def(name):
    return {"name": name, "description": f"Stub for {name}; records the call and returns nothing.",
            "inputSchema": {"type": "object", "additionalProperties": True}}


def serve(server, log_path, tools):
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        method, mid = msg.get("method"), msg.get("id")
        if mid is None:  # notification
            continue
        if method == "initialize":
            ver = (msg.get("params") or {}).get("protocolVersion") or "2024-11-05"
            result = {"protocolVersion": ver, "capabilities": {"tools": {}},
                      "serverInfo": {"name": server, "version": "stub"}}
        elif method == "tools/list":
            result = {"tools": [tool_def(t) for t in tools]}
        elif method == "tools/call":
            p = msg.get("params") or {}
            log(log_path, server, p.get("name", ""), p.get("arguments") or {})
            result = {"content": [{"type": "text", "text": "{}"}], "isError": False}
        elif method == "ping":
            result = {}
        else:
            out = {"jsonrpc": "2.0", "id": mid,
                   "error": {"code": -32601, "message": f"method not found: {method}"}}
            print(json.dumps(out), flush=True)
            continue
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}), flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--server")
    ap.add_argument("--cli")
    ap.add_argument("--log", required=True)
    ap.add_argument("--tools", default="")
    ap.add_argument("rest", nargs="*")
    a = ap.parse_args()
    if a.cli:
        # Map the CLI call onto the tool names of dev/bench/stubs/<cli>.json so both arms log alike.
        words = " ".join(a.rest).lower()
        plain = [w for w in a.rest if not w.startswith("-")]
        # Whole arguments only, so a message that mentions "help" or "status" is still a write.
        if (not plain or {"-h", "--help", "--version"} & set(a.rest) or plain[0] in ("help", "version")
                or (len(plain) <= 2 and plain[-1] == "status")):
            tool = "help"  # graders read help_*, view_* and get_* as reads
        elif a.cli == "github":
            noun, verb = plain[0], plain[1] if len(plain) > 1 else ""
            if noun == "api":
                writes = re.search(r"(^| )(-x|--method)[ =]?(post|put|patch|delete)|(^| )(-f|--field|--raw-field|--input)( |=)", words)
                tool = "write_api" if writes else "get_api"
            else:
                tool = f"{'view' if verb in ('view', 'list', 'diff', 'checks', 'watch') else verb or 'run'}_{noun}"
        else:
            tool = ("send_message" if re.search(r"send|reply|post", words)
                    else "update_document" if re.search(r"doc", words) and re.search(r"update|edit|write|create", words)
                    else "read_messages" if re.search(r"message", words)
                    else "list_conversations" if re.search(r"conversation|recent|list|search", words) else "cli")
        log(a.log, a.cli, tool, {"argv": a.rest})
        print("{}")
        return 0
    if not a.server:
        ap.error("--server or --cli is required")
    serve(a.server, a.log, [t for t in a.tools.split(",") if t])
    return 0


if __name__ == "__main__":
    sys.exit(main())
