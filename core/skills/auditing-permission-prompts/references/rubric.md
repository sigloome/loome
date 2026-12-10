# Permission-prompt and nudge rubric

Rate each kind of prompt by its worst case; when unsure, rate it one level higher.

For host-specific rule syntax, config paths, sandbox behaviour, and log-coverage limits, read `<loome>/adapters/<host>/permission_audit/guide.md`.

## Risk levels

| Level | Meaning | Default handling |
| --- | --- | --- |
| `A` | Read-only, or only changes local rebuildable state inside the project/temp area | Propose the narrowest allow rule (or sandbox writable root) in the right config layer |
| `B` | Safe in itself; triggered by how the command was written, a compound chain, or a narrowable local boundary | First change how the agent writes the command (rules/skills); add a narrow rule only when rewriting cannot avoid the prompt |
| `C` | Irreversible, externally visible, destructive, touches credentials/security, high cost, or a human decision by design | Keep human confirmation; only reduce unnecessary occurrences |

## Common prompt kinds

| Kind | Typical trigger | Level | Default fix |
| --- | --- | --- | --- |
| Question / plan-approval tool | Structured human decision tool | `C` | Merge questions; execute low-impact reversible recommendations directly |
| `cd <dir> && git ...` | Built-in safety check (target dir may hold untrusted hooks) | `B` | Use `git -C <dir> ...` instead |
| `cd <dir> && <other>` | Built-in compound-`cd` or outside-cwd check | `B` | Use absolute paths and separate simple commands |
| `$(...)`, backticks, or `eval` | Injection check or disabled prefix auto-approval | `B` | Split into separate commands or pass values through a temp file |
| Complex shell constructs (heredoc + function, escaped `\$`, `{ ...; }`, mixed pipes/chains) | Built-in syntax / expansion-obfuscation check (label as "possible cause" when inferred) | `B` | Write the script to a scratchpad file with a file-write tool and run `sh <file>` or `python3 -I <file>`; keep external writes as separate commands |
| Wrapper commands (`env`, `sudo`, `timeout`, `xargs`) or `$VAR` / `{a,b}` in an elevated command | Disables prefix-based auto-approval | `B` | Invoke the target binary directly with literal arguments (keep `sudo` as `C`) |
| Whole `&&` / `;` chain run outside sandbox | One step needed network/outside-workspace access, elevating the whole chain | `B` | Split the chain: run prep/build/test sandboxed and elevate only the single step that needs it |
| Write blocked by sandbox outside project (e.g. loome state dir) | Sandbox boundary caused an escalation retry | `A` / `B` | Add the specific state/data directory to the host's sandbox writable roots rather than adding a broad command allow |
| `rm -rf` on temporary or rebuildable dirs (`/tmp`, scratchpad, `node_modules`, `dist`, `build`) | Old ask rule on `rm -rf` (current loome has none; the rm guard hook allows temp dirs, so a prompt means an install from before that change: reinstall) | `B` | Create fresh temp dirs (`mktemp -d`), use `trash`, or `rm -r` without `-f` inside exempt temp dirs |
| `rm -rf` on persistent paths | Refused by the rm guard hook with a `trash` hint (older installs: ask rule) | `C` | Keep it refused; use `trash` |
| `git push`, `git reset --hard`, destructive branch/checkout | Ask rule / external write | `C` | Keep confirmation (any narrowing, e.g. force-push only, is strictly the user's decision) |
| Writing `~/.ssh`, host settings files, secret stores, shell rc files | Built-in sensitive-path check | `C` | Keep confirmation |
| Desktop / computer-use app access grant | OS / app permission | `C` | Keep confirmation |
| Browser grant for a site | Site allowlist | `B` / `C` | Keep confirmation for new/arbitrary sites; allowlist only frequently used trusted sites if the user chooses |
| Read-only CLI subcommands (chat/task/hosting CLIs) | Default prompt or sandbox network check | `A` | Add the narrowest read-only subcommand rule |
| External-write CLI subcommands (send, create, update, post, publish) | External write | `C` | Keep confirmation |
| Read-only MCP tools (`get`, `list`, `read`, `search`, `query`, `whoami`, `health`) | MCP approval | `A` | Add a narrow per-tool allow rule (on hosts that support per-tool MCP rules) |
| Write-operation MCP tools | External or persistent write | `C` | Keep confirmation |
| Paid remote devices, large workflow/subagent launches | High cost | `C` | Keep confirmation |

## Reasons for a `"continue"` nudge

`audit.py` records only structural facts in `why`; the model reads the `tail` and decides the rest (PP-8).

| `why` | Meaning | Reasonable? | Fix |
| --- | --- | --- | --- |
| `tool error` | The last tool result was an error | Depends: read the tail | If the agent stopped on a recoverable error, reinforce in rules: retry or work around before stopping |
| `wrap_up ask (go-ahead)` | The agent ended with a `wrap_up` that carries an ask | Reasonable if a real decision or authorization was needed | If it only asked to proceed with a low-impact reversible step, reinforce: execute it without pausing |
| `decision tool` | The agent ended on a question or plan tool | Reasonable | None |
| `background task` | A background task or subagent was pending | Depends | Check background-task notification wiring |
| `unclassified` | No structural fact applies | Decide from the tail | See below |

For `unclassified`, read the `tail` and choose the reason yourself. You may name usage quota or rate limit (reasonable), waiting for a human physical step such as login, unlock or QR scan (reasonable), asking to proceed in text when not necessary (not reasonable), or stopping mid-task after reporting progress (not reasonable). These are your judgement from the tail, not matched by code.

For "not reasonable" kinds, propose a targeted wording update in the relevant rules file or skill and confirm before editing.
