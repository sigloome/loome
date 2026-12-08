# agents-md

The optional block loome writes into a rules file that hosts read at session start (`AGENTS.md` and the like), so agents find loome's router. Decided 2026-11-27 (`docs/decisions.md`): on in the config template of a new install (owner decision D-9daa0243, 2026-12-08; existing configs are not changed); only a short when-to-use line plus a link to the router; markers `<!-- loome -->` … `<!-- /loome -->`; stateless and idempotent; the repo's own content is never touched.

New installs get `"agents_md": true` from the template. To turn it on or off in an existing install, set it in the install's `config/loome.json`:

```json
{"schema": 1, "state_root": null, "agents_md": true}
```

and run install again. Turning it off and reinstalling removes the block; uninstall removes it too.

The block (`{router}` is `.loome/core/router.md` for a repo install, `~/.loome/core/router.md` for a user install):

```markdown
<!-- loome -->
This environment uses loome. Before starting a task, read `{router}` and follow it: it holds the always-on rules and says which skill to use for what (to read or control flows with the CLI, use the `controlling-flows` skill).
<!-- /loome -->
```

Where it goes:

| Scope | File | Declared by |
| --- | --- | --- |
| repo | `<repo>/AGENTS.md` (created when missing) | this format |
| repo | `<repo>/CLAUDE.md`, only when it exists as its own file and does not contain `@AGENTS.md` (a host that reads it instead of `AGENTS.md` would miss the block otherwise) | `adapters/claude-code/` |
| user | `~/.claude/CLAUDE.md` | `adapters/claude-code/` |
| user | `$CODEX_HOME/AGENTS.md` (default `~/.codex/AGENTS.md`) | `adapters/codex/` |
| user | `~/.gemini/AGENTS.md` | `adapters/antigravity/` |

Behaviour:
- The block is appended at the end of the file after a blank line; a block that is already exactly right stays where it is, even when the user writes more after it.
- A block that differs (edited, older text) is replaced; doctor reports it as stale, and a missing block as missing.
- Removing the block also drops the blank line before it; a file left empty is deleted.
- A symlinked rules file, or one with an unmatched marker, is a conflict: install changes nothing there.
- Retention: in a repo the block is a `strip` side effect (present while working, never committed; `docs/decisions.md` 2026-11-28 retention modes). The clean filter that enforces this belongs to restore and is not written by install yet.
- Line endings are kept: a CRLF file gets a CRLF block. A file that is not UTF-8 is never read while the block is off; with it on, install reports a conflict and leaves the file alone.
- Several copies of the block are reported by doctor and merged into one; a stale block next to a current one is removed alone.
- Known limits: a user install writes `$CODEX_HOME/AGENTS.md` for the `CODEX_HOME` set at install time, so after changing it, reinstall or uninstall under the old value (as for every Codex pointer). Uninstall adds back a final newline the file lacked, and deletes a file that held nothing but whitespace before the block was added.
