# Orca adapter

Workbench link port for [Orca](https://github.com/sigloome/orca).

## Ports

- `workbench/links.py`: implements `open_with(run) -> [{"label", "command"?, "url"?}]` per [adapters/README.md](../README.md).
  When a run has a `worktree`, it returns the `orca worktree activate --worktree path:<worktree>` command so the workbench can open that worktree directly in Orca.
