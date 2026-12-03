---
name: writing-agent-clis
description: Use when designing, implementing, updating or reviewing a command-line interface (CLI) that coding agents will invoke, so commands stay plain, prefix-matchable, pipe-free and predictable.
metadata:
  loome-kind: loome
---

# Rubric: writing agent-friendly CLIs

Pass/fail checks for designing, implementing and reviewing CLIs meant to be invoked by agents (decisions: `docs/decisions.md` (install-and-scope decisions) 2026-11-27, "The command line is mainly for agents, not for people"; `docs/decisions.md` (permissions-and-prompts decisions) 2026-11-29). Apply every applicable check during design (`D`), code review (`R`), and test authoring (`T`). A CLI change is ready only when all applicable `Must-fix` checks pass.

## Why these checks exist

Agent hosts allow commands by static prefix rules (`tool subcommand ...`) and prompt or block whenever a shell line adds `cd`, variables, loops, pipes, redirects, or `; echo $?`. Designing the CLI itself around plain single commands, built-in output flags, and stable exit codes eliminates needless permission prompts and brittle shell post-processing.

## Checks

When: `D` design and implementation, `R` review, `T` testing.

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| CLI-1 | **Plain single commands:** every common workflow runs as one command with literal leading subcommands (`tool subcommand [flags]`) requiring no `cd`, shell variables, loops, `;`, `&&`, or `||`. Operations that take multiple inputs accept repeatable flags (`--text a --text b`) or multiple positional refs instead of forcing a shell loop. | D, R | Must-fix |
| CLI-2 | **Output flags instead of pipes:** commands that list, search, or inspect provide built-in shaping flags (`--brief`, `--json`, `--limit N`, `--offset N`, `--clip N`, `--all`, `--quiet`) and bound long output by default with a truncation notice naming the flag for full output, so callers never pipe to `head`, `tail`, `grep`, `jq`, or `wc`. | D, R | Must-fix |
| CLI-3 | **Self-describing output and user-facing IDs:** stdout ends with an explicit verdict and, on failure or drift, the exact next or repair command (so callers never append `; echo $?`). Records lead with the user's own number or identifier (keeping internal IDs/aliases in full or `--json` output). Diagnostics and usage errors go to stderr, never mixed into machine-readable stdout. | D, R | Must-fix |
| CLI-4 | **Stable, documented exit codes:** every command obeys one small, fixed exit-code contract documented in `--help` and tests: `0` success/no-op, `1` domain/check failure or blocked/conflict/approval-needed, `2` invalid input or cannot run (nothing changed), `3` partial success or needs user action (when applicable). Expected errors print a concise message to stderr and never dump a traceback. | D, R, T | Must-fix |
| CLI-5 | **Read-only vs write separation:** read-only commands (`status`, `list`, `get`, `q`, `check`, `--help`) never mutate files, never execute untrusted repository code or hooks, and live under distinct subcommand prefixes from mutating commands so hosts can allow reads without allowing writes. | D, R | Must-fix |
| CLI-6 | **Plan, dry-run, and approval gates for mutations:** mutating commands validate all inputs before writing anything, support `--dry-run` (printing the plan with zero side effects), are safe to rerun idempotently where applicable, and require explicit confirmation (interactive TTY prompt or an explicit flag such as `--approve` or `--strategy`) before destructive, irreversible, or conflicting writes. | D, R, T | Must-fix |
| CLI-7 | **Non-interactive safety:** when stdin is closed or not a TTY (`!isatty()`), commands never hang waiting for input; interactive flows fail fast with exit `1` or `2` and print the exact non-interactive flag to pass. | D, R, T | Must-fix |
| CLI-8 | **No secret leaks:** secrets are never passed as plain argv flags or echoed to stdout, stderr, reports, or backups. Secret inputs come from hidden TTY prompts, `--stdin`, `--from-env VAR`, or a password-manager command, and credential files are written with mode `0600`. | D, R, T | Must-fix |
| CLI-9 | **Path and working-directory independence:** commands accept explicit target paths (`--repo`, `--to`, `--from`, `--out`) so callers never run `cd <dir> && <tool>`. Run-time outputs obey `<loome>/core/rules/artifact-placement.md` and never write inside read-only install or skill directories. | D, R | Must-fix |
| CLI-10 | **Structured machine output (`--json`):** when `--json` is supported, stdout emits one valid JSON document (or documented JSONL) in UTF-8 (`ensure_ascii=False`) with stable keys and no interleaved prose; `--json` never prompts interactively on stdout. | D, R, T | Suggestion |
| CLI-11 | **Concise `--help` and `status` summary:** `--help` on the root and every subcommand states arguments, defaults, and exit codes clearly. Stateful tools provide one read-only `status` command summarizing active state and exact copyable commands so agents do not explore with `ls`, `cat`, or `find`. | D, R | Suggestion |
| CLI-12 | **Isolated end-to-end CLI tests:** tests invoke the real CLI entrypoint via subprocess with a fake `HOME`, closed stdin (`DEVNULL`), and temporary directories, verifying exit codes, stdout/stderr contracts, `--dry-run`, non-interactive behavior, and on-disk side effects. | R, T | Must-fix |

## Not reported

- Internal helper scripts that are never invoked directly by agents (only called by hooks or another CLI).
- Legacy flags kept solely for backwards compatibility with existing scripts, provided the documented agent-facing invocation passes `CLI-1` to `CLI-12`.

## How to apply and report

- **During design/implementation (`D`):** check each `Must-fix` clause before finalizing the command grammar, flags, output format, and exit codes.
- **During review (`R`):** cite the clause ID (`CLI-1`..`CLI-12`), file and line, and the concrete failing invocation or missing behavior. Only write "CLI rubric passed" after verifying every applicable check against the code and test output.
