# Shell commands, permission prompts, deleting files and temp folders

Sources: workspace root `AGENTS.md` (the rules on calls that trigger permission prompts, writing commands, and deleting files; 2026-11-28), `modules/agent-tooling/README.md` (avoiding prompts for temporary work, user decision 2026-11-25) and `modules/agent-tooling/docs/temp-folders.md` (2026-11-26).

## Calls that trigger a permission prompt

Before such a call, say three things in the message: why it is needed, what could go wrong, and whether it can be allowed permanently.

- When it can be allowed, give the narrowest rule (for example `Bash(npm test *)`) and say whether it belongs in the project-level host settings (for example a project `.claude/settings.json`) or the machine-local settings (for example `settings.local.json`).
- When it cannot, say why (a one-off operation, it writes to an external system, the scope cannot be narrowed, and so on).
- The command's description (for example the Bash tool's `description`) says what the command does and why, because it is the only explanation the permission dialog shows.
- When delegating to a subagent, require the same in the brief. A subagent's prompts are forwarded to the main session; the main agent adds the three points in its message.

## Writing commands with fewer needless prompts

- Work on another directory or repo with `git -C <path>` and absolute paths, not `cd … &&`.
- Delete temporary files as the deletion rule below says.
- Merge several read-only queries into one command when you can.
- Write multi-step shell work as a script in the session's scratchpad and run it as one command, `sh <script path>`. Do not write long one-liners with nested `cd`, `$(…)` or `||` / `&&` chains: hosts' built-in safety checks prompt on such combinations, and allow rules cannot let them through. A command that needs its own approval (a push, a delete, a deploy) never goes into the script: the permission rules cannot see it there.
- Redirect to a literal absolute path (`> /abs/file`), never to one built from a variable (`> $S/file`); write files with the file-write tool.

## Commit and push

One plain command per step; a push chained with other steps, or in a temporary script, is refused by the commit gate with this rewrite.

1. Before committing or pushing, `git -C <abs repo> fetch origin <branch>` first; if the remote moved, `git -C <abs repo> rebase --autostash origin/<branch>`, resolve conflicts (`DP-6`) and retest (`DP-5`).
2. Write the commit message with the file-write tool, then `git -C <abs repo> commit -F <abs file>`. With `-m`, a message that mentions a push can match the push rules.
3. Record the tests of the commit: `delivery.py test run …` prints the testrun alias.
4. Push a shared branch the owner listed: `python3 -B ~/.loome/core/delivery-workflow/delivery.py branches push --repo <abs repo> --branch <name> --run <testrun>`. It does not prompt where the host's rules already let this python3 command run (as in bypass mode), and refuses main, release and production branches, unlisted branches, a remote with commits you have not merged, and commits without a passing run or with an unanswered failed one. It cannot force.
5. Any other push is a plain `git -C <abs repo> push …`, which asks. Do not work around a refusal of step 4.

The list is `push_branches` in `~/.loome/config/loome.json`. It is a permission: only the owner edits it. An agent prepares the entry and shows it.

## CLI authentication failures

When a CLI fails authentication (for example HTTP `401`/`403`, expired OAuth token, or missing login session), stop, report that the step is blocked on auth, and give the user the exact re-login command to run. Never read `~/.loome/secrets.env` (or any local secret file) to extract credentials or bypass CLI authentication.

## Deleting files

Delete with `trash <path>` (built into macOS as `/usr/bin/trash`; files can be restored from the Trash), not `rm`, `unlink` or `find -delete`. Files in temporary directories (the session scratchpad, `/tmp`, the project's agent temp folder below) are exempt. Existing `rm` in repository scripts is left as is. A host hook may back this rule up (the rm guard); the rule applies without it.

For temporary work, avoid prompts altogether: create a new temporary directory each time (`mktemp -d` or a new name) instead of emptying and reusing one, and leave cleanup to the scratchpad's lifetime. Add temporary worktrees at a new path each time. When a file outside temporary directories really must be deleted, use `trash <path>` as its own short command, not buried in a long script, and do not switch to a recursive delete or `find -delete` to get around the prompt.

## Git cleanup and experiments

- **Fast-forward a local branch** with `git fetch . <src>:main` (for example `git fetch . feat/x:main`), not `git push .`: it is local and fast-forward only. Git refuses it while `main` is checked out in a worktree; in that case run `git merge --ff-only <src>` inside the worktree that has `main`.
- **Sync scratch repos in tests** with `git fetch <path>`, not `git push`.
- **Several branches:** merge them locally one after another and push `main` once at the end, when pushing `main` is permitted at all.
- **Clean up** with `git worktree remove <path>` and `git branch -d <branch>`, without `--force` and without `-D`. Git refuses a worktree with uncommitted or untracked changes and a branch that is not merged; do not add a force flag to get past that, report it. Run `git branch -d` from the checkout that has `main`: it checks the branch against its upstream, or else the current HEAD, so it is not proof of a merge into `main` from anywhere else. It also refuses a branch that was merged as rebased, cherry-picked or squashed commits (they are not ancestors of `main`). For that case first verify the content as the development process says (`git cherry <main> <branch>` shows every patch already in `main`, and the content check passes), then delete it with `git branch -D <branch>` as its own short command; never use `-D` as the first attempt.
- **Before/after experiments** (run a test with and without a change, compare outputs) go in a temporary worktree at a new path: `git worktree add <new path> <ref>`. Do not flip files in the main checkout with `git checkout -- <file>` or `git stash`, which can lose edits other sessions or the owner have there.
- **Multi-step chains** (a loop over worktrees or branches, `cd` plus several git commands) go in a script file in the session scratchpad, written with the Write tool, using `git -C <path>` throughout, and run as one command (`sh <script>`).

## Agent temp folders inside a project

Temporary directories an agent creates inside a project use a fixed name pattern, so the name alone shows that an agent made it and it can be deleted at any time; the agent deletes it without asking (user decision, 2026-11-26).

```
<state-root>/tmp/agent-<YYYYMMDD>-<topic>/
```

`<state-root>` is the output of `python3 <loome>/install/loome.py state-root`. A project may set another base with `paths.agent_tmp` in `.loome/config/project.json` (the workspace used `local/tmp/`).

- `<YYYYMMDD>` is the creation date; `<topic>` is lowercase English with hyphens, at most 24 characters, for example `agent-20261126-bot-trial/`.
- Keep the path short: a directory that holds a Unix socket must keep the full path plus file name within 104 bytes, which is a common reason not to use the session scratchpad.
- Use it only for temporary files that must live inside the project, for example because they must be inside the session's folders, readable by a local service, or within the path-length limit. Otherwise use the session scratchpad or the system temp directory (see `artifact-placement.md`).

Rules:

1. **Directories matching the pattern belong to agents.** When the task ends or the directory is no longer needed, an agent may delete it without asking, including matching directories left by earlier sessions.
2. **Leave anything that does not match.** Other files and directories in the temp base (such as material the user put there) are not deleted automatically; ask first.
3. **Never hold the only copy.** Move conclusions and records worth keeping to their proper place (the requirement record, `paths.process_records`, project docs and so on) before deleting the directory.
4. **Delete secrets as soon as they are used.** Credentials and authorization files copied from local configuration may only be placed here, with directory mode `0700` and file mode `0600`, and are deleted with `rm` right after use (the rm guard allows `rm` inside the temp base; do not use `trash`, which would leave the credentials in `~/.Trash`), without waiting for the task to end.
5. **Check the path before deleting.** Write the full path, confirm it is inside the temp base and that its name starts with `agent-`, and do not delete several directories with a wildcard.
