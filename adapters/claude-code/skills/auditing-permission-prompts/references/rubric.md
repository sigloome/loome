# Risk levels

Rate each kind of prompt by its worst case; when unsure, rate it one level higher.

| Level | Meaning | Handling |
|---|---|---|
| A | Read-only, or only changes things on this machine that can be regenerated | A narrowest-form allow rule can be added |
| B | Safe in itself; only the way it is written triggered a check, or it can be bounded with a very narrow rule | First change how the agent writes it; add a narrow rule only if that is not possible |
| C | Irreversible, externally visible, destructive, involves credentials or security, high cost, or is meant to be the user's decision anyway | Keep the confirmation; only find ways to reduce unnecessary occurrences |

## Common kinds (this machine's data, 2026-11)

| Kind | How it is triggered | Level | Fix |
|---|---|---|---|
| `AskUserQuestion` | The question tool | C | Merge questions; do items with a recommendation that are low-impact and reversible directly as recommended |
| `cd <dir> && git ...` | Built-in check (the target directory may carry an untrusted hook) | B | Use `git -C <dir> ...` instead |
| Commands containing `$(...)`, backticks or `eval` | Built-in injection check | B | Split into several commands, or pass the value through a file |
| Complex shell constructs (a shell function plus a heredoc, an escaped `\$`, `{ ...; }`, an inline `git push` mixed in) | Built-in check, the UI shows "expansion obfuscation", often hit together with an ask rule | B | First use Write to put the script in a file, and write the command as just `python3 -I <file>` or `sh <file>`; write `git push` as a separate command |

The shell-syntax signals (heredoc, `cd $VAR`, `${...}`, `$(...)`, multi-line, paths outside the working directory) each **did not prompt on their own** in the 2026-11-28 bypass-mode test (each was tried as a harmless command, and no new prompt appeared in the logs). The script labels them "possible cause" and uses them only when no ask rule matched; conclusions should rest on the reason the user pastes from the UI, or on a reproduction.
| A compound command that `cd`s outside the working directory and then runs something | Built-in check | B | Use absolute paths, and write them separately |
| `rm -rf` of temporary directories or build output | The user's ask rule | B | Use `trash`, or `rm -r` without `-f` |
| Other `rm -rf` | The user's ask rule | C | Keep the confirmation |
| `git push`, `git reset --hard` | The user's ask rule | C | Keep the confirmation; whether to relax it is the user's call, e.g. ask only for force pushes |
| Writing `~/.ssh`, `~/.claude/settings*`, shell configuration files | Built-in sensitive-path check | C | Keep the confirmation |
| computer-use `request_access` | App grant | C | Keep the confirmation |
| Browser grant for a new site | Site grant | B | In the extension, have the user choose "always allow" for the frequently used sites |
| Read commands of a chat-platform CLI | Built-in check | A | Add a narrow rule for the read-only subcommands |
| Send, create, modify via a chat-platform CLI | Writes externally | C | Keep the confirmation |
| Read-only MCP tools (get, list, search, etc.) | MCP | A | Add an `mcp__<server>__<tool>` rule |
| Write-operation MCP tools | MCP | C | Keep the confirmation |
| Workflow, paid remote devices | Built-in check, and high cost | C | Keep the confirmation |

## Reasons for a "continue" nudge

| Reason | Reasonable? | Fix |
|---|---|---|
| Waiting for the user to do something physical (log in, unlock, scan a code) | Reasonable | None |
| A real decision or authorization is needed | Reasonable | None |
| Usage quota exhausted | Reasonable | None |
| Asking to continue when it is not necessary | Not reasonable | State in the rules: do items with a recommendation that are low-impact and reversible directly |
| Stopped after reporting although steps remain | Not reasonable | State in the rules: if not blocked, carry on and finish |
| A background task ended without a callback | Depends | Check whether the background notification is delivered properly |

For the "not reasonable" kinds, write the fix into the relevant `AGENTS.md`, skill or memory. Discuss it with the user before changing anything.
