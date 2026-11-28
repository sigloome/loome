---
name: auditing-permission-prompts
description: Use when the user asks why sessions keep asking for permission or stalling for "继续", wants to review recent permission prompts or continue nudges across current and archived Claude desktop sessions, or wants to know which prompts can safely run automatically — e.g. "分析一下最近的权限弹窗", "哪些可以自动放行", "为什么老要我点允许", "为什么老停下来让我说继续".
metadata:
  loome-kind: loome
  source: workspace modules/agent-tooling/skills/auditing-permission-prompts @ 037ffd8
---

# Permission prompt and "continue" audit

Summarize the permission prompts and "continue" nudges in recent sessions (archived ones included), classify them by risk, and propose the narrowest change that lets the safe ones run automatically; dangerous, irreversible or expensive operations always keep human confirmation. This skill only reads logs and transcripts; it changes no settings.

`<loome>` is the loome install in use: `<repo root>/.loome/` when the repo has a repo-level install (`.loome/install-ledger.json` exists), otherwise `~/.loome/`. `<state-root>` is the output of `python3 <loome>/install/loome.py state-root`. Project config is `.loome/config/project.json` in the project repo, key `paths.<name>` (relative to the repo root unless absolute).

## Data sources

| Source | Content |
|---|---|
| `~/Library/Logs/Claude/main*.log` | Every prompt: `Emitted tool permission request <id> for <tool> in session local_<uuid>`, and the response `decision=once/always/deny`; the time difference is the wait time |
| `~/Library/Application Support/Claude/claude-code-sessions/**/local_*.json` | The mapping from desktop sessions to CLI sessions (`cliSessionId`, `lastAssistantCliSessionId`), plus `isArchived` and `permissionMode` |
| `~/.claude/projects/*/<cliSessionId>.jsonl` and its `subagents/*.jsonl` | The actual commands. A subagent's prompt is shown in the parent session, so the subagents must be read together |
| `~/.claude/settings.json`, project `.claude/settings.json`, `.claude/settings.local.json` | Existing allow / ask / deny rules |

The logs do not record the reason for a prompt (the reason shown in the UI, such as "expansion obfuscation", is in neither the logs nor the transcripts), so the "trigger mechanism" column is inferred. When the user pastes the reason shown in the UI, that takes precedence. Only the macOS desktop app is supported for now.

In bypass mode, a Bash prompt has only two sources: the user's ask rules, and the built-in safety checks (shell syntax, cd, paths outside the working directory, sensitive paths). The latter cannot be turned off with allow rules or by switching modes; only the way the command is written can change. The script classifies in the order "ask rule -> shell syntax -> cd -> other", and ask rules are matched only against the start of a subcommand. The shell-syntax class is an inferred possible cause: tested on 2026-11-28, a lone heredoc, `cd $VAR`, `${...}`, `$(...)` and a multi-line command each triggered no prompt; a prompt appeared only when several forms were nested together. In the report write "possible cause", never a definite cause.

## Steps

1. **Run the script.** The result directory defaults to `paths.permission_audit` in the project config, else `<state-root>/permission-audit/<date>/`; the environment variable `PERMISSION_AUDIT_DIR` overrides it:

   ```bash
   python3 "${CLAUDE_SKILL_DIR:-<this skill's directory>}/scripts/audit.py" <result directory> --days 14
   ```

   The script classifies "path outside the project" against a project root, which defaults to the git top-level of the current directory (else the current directory); pass `--project-root <path>` to change it. It writes `permissions.json`, `nudges.json` and a terminal summary (by day, tool, mechanism, decision, risk, kind); the saved commands are all redacted. When the match rate is below 90%, find out why before drawing conclusions.
2. **Review the classification.** Look at the examples of each kind against [references/rubric.md](references/rubric.md). The script's regexes are only a first pass; kinds such as `bash other` and `rm -rf` need a human look at the command before deciding A/B/C. For "continue" nudges, read the `tail` in `nudges.json` to judge why the session stopped. A session forked from another session copies its history, so the same nudge may appear more than once; the numbers after de-duplicating by uuid are the ones to use.
3. **Write the report** as `report.md` in the same result directory:
   - totals, match rate, time range, share of archived sessions;
   - a table by kind: count, median and p90 wait, risk level, redacted example, suggested change;
   - "continue" nudges grouped by reason, with the fix;
   - a separate list of kinds that "keep human confirmation", with the reason.
4. **Propose changes and wait for the user to approve them one by one.** There are three kinds of change:
   - **Rewrite the command (preferred for class B)**: adjust how the agent writes commands, and put it into the relevant `AGENTS.md` or skill, e.g. use `git -C <dir>` instead of `cd <dir> && git`, use `trash` or `rm -r` instead of `rm -rf` for temporary directories, and split compound commands that contain `$(...)`.
   - **Add an allow rule (class A)**: give the narrowest form and the file it belongs to. Put read-only rules in the user-level `~/.claude/settings.json` (a project-level `.claude/settings.json` may be Git-ignored, and a worktree of a business repository is a separate project directory); put rules that only apply to local paths in `settings.local.json`.
   - **Change an ask rule**: only the user can decide this, and say what the relaxation would additionally let through.

   Each time, state why it is needed, the possible danger, and whether it can be allowed permanently. After approval, write it through the `update-config` skill.
5. **Compare with the previous result.** When there is a previous result directory, compare the count of each kind to confirm that the changes took effect.

## Never automate

Even if the user asks to "allow everything", the following only get a suggestion, with the reason for keeping confirmation:

- modifying or deleting ask or deny rules, switching permission mode, or clicking "Allow" on the user's behalf;
- operations that write to external systems: `git push`, sending messages, writing to task platforms, code-hosting platforms or chat platforms, publishing;
- irreversible or destructive operations: `rm -rf` outside temporary directories, `git reset --hard`, force pushes, deleting data;
- credentials and security: `~/.ssh`, the keychain, shell configuration, `sudo`, `launchctl`;
- computer-use app grants, and browser grants for new sites;
- high-cost operations: paid remote devices, Workflows and large batches of subagents, long large-scale computation;
- `AskUserQuestion` and plan approval themselves. The count can only be reduced by asking fewer unnecessary questions, never by auto-approving them.

Note the precedence deny > ask > allow: adding an allow rule cannot override an ask rule.

## Relation to the built-in skill

The built-in `fewer-permission-prompts` assumes the session runs in default permission mode and only adds allowlist entries for read-only commands. When sessions mainly run in bypass mode, it finds almost nothing to add. This skill borrows only its read-only command judgment as the basis for class A.

## Outputs and cleanup

| Path | Nature | Can it be regenerated | When uninstalling |
|---|---|---|---|
| `paths.permission_audit`, default `<state-root>/permission-audit/<date>/` (or `PERMISSION_AUDIT_DIR`) | Local process record, redacted | Yes, but old data is lost once the logs rotate | Keep; the user decides whether to delete it |

This skill's directory stores no data.
