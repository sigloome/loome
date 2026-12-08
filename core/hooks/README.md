# hooks

loome's built-in agent hooks, ported from the workspace. Each is declared once in [pointers.json](pointers.json) as a `hook` on a common event, with an `id`; every host adapter maps it into its own hook file (see [install/README.md](../../install/README.md)). The scripts use only the Python standard library, read the host's hook JSON on stdin, and treat malformed input as "allow". They never write into the repository they check.

| id | event / matcher | script | blocks with exit 2 when |
| --- | --- | --- | --- |
| `session-rules` | `session_start` / (none) | [session_rules.py](session_rules.py) | never; prints the always-on rules of [core/router.md](../router.md) (with `<loome>` spelled as loome's permission rules match it), then the project's own rules (`rules.md` of the project config: `.loome/projects/<slug>/config/` in the central place when the project has one, else `.loome/config/` at the root of the session's repo, from `loome migrate config` or written by hand; in a business repo without its own `.loome/config/`, the rules of the project whose registry lists it, from the map `loome repos sync` writes, see install/README.md), then the user's own rule extensions, as `additionalContext`. Project and personal rules are added only while the whole output stays within 9000 characters and an estimated 2450 tokens (Claude Code previews only 2,000 characters past 10,000; Codex's default cap is 2,500 tokens): loome's rules always go in whole (a test keeps them well under the budget); project or personal rules that don't fit become a pointer to their files, and a pointer that doesn't fit either is left out |
| `commit-gate` | `pre_tool_use` / `Bash` | [commit_gate.py](commit_gate.py) | a `git commit` would take a Markdown file over a BLOCK budget, a file staged in a restored clone whose retention mode is strip or ignore, or the branch's gate evidence fails |
| `rm-guard` | `pre_tool_use` / `Bash` | [rm_guard.py](rm_guard.py) | `rm`, `unlink` or `find -delete` targets something outside a temporary directory (use `trash`) |
| `secret-guard` | `pre_tool_use` / `Read\|Edit\|Write\|MultiEdit\|NotebookEdit\|Grep\|Glob\|Bash` | [secret_guard.py](secret_guard.py) | a tool reads, edits, searches or dumps `~/.loome/secrets.env` (or any configured dotenv resolver), or calls `secret-headers` / `secret-exec` with an env dumper; lets `loome doctor`, `status`, `secret check` and legitimate `secret-exec -- <tool>` run inside sandboxes |
| `doc-size` | `post_tool_use` / `Write\|Edit\|MultiEdit` | [doc_size.py](doc_size.py) `hook` | the edited Markdown file is over its budget (WARN or BLOCK), so the agent splits it now |
| `capture-prompt` | `user_prompt_submit` / (none) | [capture_ledger.py](capture_ledger.py) `prompt` | never; appends raw user prompts from in-scope repos (`loome`, project, mapped business repos) to the private machine-local ledger `<state-root>/capture/ledger.jsonl` (0600, 90-day retention, never exported) |
| `capture-stop` | `stop` / (none) | [capture_ledger.py](capture_ledger.py) `stop` | never; appends `last_assistant_message` to the same ledger so short user replies pair with the question they answered |
| `feedback-trigger` | `stop` / (none) | [feedback_trigger.py](feedback_trigger.py) | never; after a turn starts a detached `delivery.py feedback reconcile --notify` for the session's project, debounced per project (one run at a time via a non-blocking flock held by the child, none within `delivery.pipeline.trigger.min_interval_minutes`, default 30, of the last start); the run's exit code and redacted stderr tail go to `<state-root>/feedback/trigger-<id>.status.json` (0600). Skips silently without a project config, without a `suggest`/`enforce` stage, without sessions consent, or in a bot/cloud environment; returns in about 60 ms |
| `records-sync` | `stop` / (none) | [records_sync_hook.py](records_sync_hook.py) | never; after a turn, when the local store (`loome.db` or its WAL) is newer than the last successful records push, starts a detached `loome.py sync --records-only --debounce 30` (its lock coalesces overlapping turns; after a failed sync it waits for a new write before trying again). Runs outside the agent's Bash sandbox, so the pull and push can write `.git`. Skips silently with `"sync": {"auto": false}` or `{"push": false}`, `LOOME_RECORDS_SYNC=0`, a bot environment, or no upstream on the env or central repo |
| `capture-ask` | `post_tool_use` / `AskUserQuestion` | [capture_ledger.py](capture_ledger.py) `ask` | never; appends structured question/answer payloads when the host exposes them |

Host commands are `f="{loome}/core/hooks/<script>"; [ -f "$f" ] || exit 0; exec python3 "$f"`: once the install is gone the pointer does nothing instead of blocking every tool call.

Every script's entry point runs through [hook_timing.py](hook_timing.py), which measures wall time. A run of 3 s or more (`SLOW_SECONDS`) is appended to the feedback signal log as a `tool_error` with `error_class: slow_hook` and the hook name as `tool` (same consent gates as `signal_hook.py`); the detail names the exit code, host event and tool. Fast runs write nothing. It does not cover a hook the host kills on its own timeout (the wrapper cannot record on SIGKILL), nor interpreter startup and imports before the wrapper starts; host timeouts are the separate `hook_timeout` error class. `feedback_trigger.py --run` (the detached reconcile) is not timed. `rm_guard.py` is not yet routed through it.

## Which hosts register which

A host adapter registers every hook unless its `hook-host` lists the id in `skip_hooks`; each adapter's README says which it skips and why. The version-control adapter's commit hook (repo installs only) also runs `doc_size.py check --staged`.

## Session rules

loome's always-on rules reach every session through this hook, not through `AGENTS.md`; the `AGENTS.md` block stays optional and off by default (`docs/decisions.md`, 2026-11-28 "always-on rules through a session-start hook").

- The script prints `{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": …}}`. The context is the "Always-on rules" section of the installed `core/router.md`, with its relative links made absolute, after one line naming the router, the install root (`<loome>`) and `core/rules/`. It is about 4.6k characters. The skill table and the full rules stay in the files, and the context points to them.
- No matcher, so Claude Code runs it for every SessionStart source: `startup`, `resume`, `clear` and `compact`. After compaction the rules come back.
- Codex maps the common `session_start` event to its SessionStart; its SessionStart `additionalContext` reaches the session (tested; `adapters/codex/capability-map.md`, "hook output" row). Re-injection after compaction on Codex is not verified: see the codex adapter README.
- With both a user and a repo install, inside that repo only the repo install's hook injects (the user install's hook sees `<repo>/.loome/install-ledger.json` and prints nothing), so the session gets one copy and the `<loome>` the router defines.
- A missing router, or a router without the section, prints nothing and exits 0. Stdin that is not JSON is ignored.

## Commit gate

- **Gate evidence** lives in the state root of the active install: `<state root>/requirements/<id>/gate-evidence.json` for the integration branch and `<state root>/requirements/<id>/<direction>/gate-evidence.json` for each direction. The file whose `branches` lists the current branch is checked by the delivery workflow's gate checker, found in the install as `*/skills/*/scripts/check_gate.py` (CLI `--evidence <file>`: exit 0 pass, 1 block with the reason on stdout). With no checker installed, or if it crashes (any exit other than 0/1, or a traceback), the commit is allowed with a note. Two files claiming one branch block. No file: allowed, with a hint.
- Commits in the repository that holds the state root (and a repo install's own repository) are not gate-checked, like the workspace's own commits.
- **Doc budgets at commit.** The Markdown files the commit takes are checked against the repo's budget: the staged ones; with `-a` / `--all` also modified tracked files; with pathspecs the working-tree copies of the named files (plus the staged ones for `-i`); a BLOCK overrun blocks. This gives user installs, which set no commit hook in version control, the commit-time check the workspace got from its own pre-commit hook.

## Doc-size budgets

One implementation for the commit check, the post-edit hook and the CLI (`doc_size.py check [--config FILE] [--staged | FILE...]`, exit 0/1/2 as the workspace's `check-doc-size.sh`). It replaces the workspace's `check-doc-size.sh`, its post-edit hook wrapper and the bot's `doc_size_hook.py`, which repeated the same rules.

- Budget file: `doc-budget.conf` of the repo's own project config (the central place's, else `<repo>/.loome/config/`) only; a repository without one (for example one the user does not control) is not checked. Budgets are per project, so there is no install-wide fallback. Format unchanged from the workspace (`<mode> <max_lines> <max_chars> <max_bytes> <pattern>`, first match wins, `*` also matches `/`).
- The hook does not need git: when git cannot read the repository (a sandbox), the root is the hook input's `cwd`.

## Differences from the workspace versions

- rm guard: a payload without `cwd` falls back to the process cwd, not a host-specific project-dir variable. `<cwd>/local/tmp` and `<state-root>/tmp/agent-*` (the install's resolved state root, where `rules/shell-commands.md` keeps agent temp folders) are allowed temporary roots. `core/permissions.json` has no ask rule for `rm -rf`, so this guard alone decides: temp deletes run, the rest is refused with the `trash` hint.
- commit gate: evidence is under the state root's `requirements/` instead of `<workspace>/local/requirements/` (the same place when `LOOME_STATE_ROOT` is the workspace's `local/`); the checker is found in the install instead of imported from the workspace; the doc-budget check at commit is new; messages name evidence relative to the state root.
- doc size: no `--config` means the repo's `.loome/config/doc-budget.conf` (the workspace script required `--config`); the hook also accepts an absolute `--config`. A limit that is not a number never reports, as before.
- Commit detection is the workspace's: `sudo git commit`, `env git commit` and `sh -c "git commit"` are not seen, as before.
