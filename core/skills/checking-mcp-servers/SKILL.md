---
name: checking-mcp-servers
description: Use when MCP tools are missing, failing to connect, or returning connection errors, or before relying on project MCP servers (task platform, code hosting, design tools) after changing their configuration.
metadata:
  loome-kind: loome
  source: workspace modules/agent-tooling/skills/checking-mcp-servers @ 037ffd8
---

# Checking MCP servers

Do one handshake with every stdio MCP server in the connector configuration: `initialize` -> `tools/list`, and report whether it connects and how many tools it has. Read-only; it calls no business tools.

`<loome>` is the loome install in use: `<repo root>/.loome/` when the repo has a repo-level install (`.loome/install-ledger.json` exists), otherwise `~/.loome/`.

```sh
python3 <this skill's directory>/scripts/check_mcp.py [path]
```

The file format is detected from its content:

- A loome connectors file (`<loome>/config/connectors.json`, with a top-level `servers`): stdio servers that have secret env entries (`{"secret": NAME}`) are launched through `python3 <loome>/install/loome.py secret-exec --env VAR=NAME ... -- command args...` (loome.py is found next to the connectors file, at `<config>/../install/loome.py`); plain `{"value": ...}` entries are passed as env.
- A host MCP file (`mcpServers`, e.g. a project `.mcp.json`): launched directly, with its `env` passed to the child process.

With no argument, the default is `<loome>/config/connectors.json` if it exists, otherwise `.mcp.json` in the current directory.

Example output: `gitlab: handshake OK, 39 tools`; on failure it gives the reason (process exit code, timeout, initialize error).

- The server command must be on PATH (e.g. node managed by nvm); the variables in `env` are passed to the child process.
- Only stdio servers with `command` + `args` are covered; HTTP/SSE (`url`) servers are not checked.
- A successful handshake only shows that the process can start and the protocol works; it does not mean the credentials have permission for a specific project; verify permissions separately with a read-only tool.
- Never print or record the credentials in `env`, and never print resolved secret values.

## Outputs and cleanup

Writes no files; to uninstall, remove this directory and the skill links that point to it.
