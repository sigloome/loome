---
name: managing-user-extensions
description: Use when a user wants to add, list, turn off, update or remove their own skill, hook, rule, MCP connector or an add-on from someone's git repo, so it is kept in their own loome config and follows them to other machines; also when doctor reports a missing external extension or an extension clash.
metadata:
  loome-kind: loome
---

# Managing a user's own extensions

Every loome user, not only the owner, can plug in their own add-ons. They live in that user's env repo (the person layer), never in a project repo, so colleagues never get them. Design: `docs/decisions.md` ("2026-11-28 (user extensions …)"); format: `install/README.md` ("User extensions").

`<loome>` below is the user install, `~/.loome/`; `<src>` is a loome source checkout. `list` and `check` run from `<loome>/install/loome.py`. Mutating commands (`add`, `enable`, `disable`, `remove`) run from `<src>`, like `restore`.

## Pick the kind

| The user has | Kind | Add with |
| --- | --- | --- |
| A skill directory with `SKILL.md` (a "command" is a skill too) | `skill` | `ext add skill NAME --from DIR` |
| A script to run on a host event | `hook` | `ext add hook NAME --from FILE --event EVENT [--matcher RE]` |
| A short always-on rule or practice (Markdown) | `rule` | `ext add rule NAME --from FILE.md` |
| An MCP server | `connector` | `ext add connector NAME --server '<JSON>'` |
| Any of the above maintained in someone else's git repo | `external` | `ext add external NAME --git URL --ref COMMIT [--path SUBDIR] [--of skill\|rule]` |

- Events: `session_start`, `pre_tool_use`, `post_tool_use`, `user_prompt_submit`, `stop`, `session_end`.
- `--hosts claude-code,codex` limits where a skill, hook or rule shows up (omit for all hosts).
- Hook runtime state goes in `$LOOME_EXT_STATE`, never next to the script (restore replaces `~/.loome/user/` as a whole).

## Rubric

| ID | Check | What passes | When it applies | Level |
| --- | --- | --- | --- | --- |
| `EXT-1` | Inspect before mutating | Run `python3 <loome>/install/loome.py ext list` first; for an existing extension use `enable`, `disable`, or `remove` instead of re-adding | Every extension change | Must |
| `EXT-2` | Valid, clash-free name | Use a lower-case name (`a-z`, `0-9`, `.`, `_`, `-`) that does not clash with a loome skill or hook; if a project skill shares the name, rename the user's extension | Adding or renaming an extension | Must |
| `EXT-3` | Secrets by name only | Connectors reference secrets as `{"secret": "NAME"}` and never store raw values in the env repo; on exit `3` tell the user which secret name to set in `~/.loome/secrets.env` or their secret store | Adding or updating a connector | Must |
| `EXT-4` | Auto-sync env repo on mutation | Run `python3 <src>/install/loome.py ext add\|enable\|disable\|remove …` (`--person <env repo>` on first run; later runs reuse the recorded one). By default it updates the env repo, restores this machine, commits only the paths changed by this extension action (leaving other uncommitted work in the env repo untouched), and pushes to the env repo's upstream. Pass `--no-push` to keep the commit local; with no upstream or `sync.push=false` it commits locally without pushing | Every `ext add`, `enable`, `disable`, or `remove` | Must |
| `EXT-5` | Multi-device pull and conflict safety | Other machines pulling the env repo via `loome sync` or the background stop hook automatically restore unapplied person-layer config (`extensions.json`, `skills/`, `rules/`, `hooks/`, `connectors.json`, `environments/`) and refresh host pointers when there are no conflicts. When `~/.loome/user/` has local hand-edits or a host file conflicts, auto-restore refuses without overwriting and reports the `restore` command; copy hand-edits into the env repo before restoring. `bot` environments never auto-apply personal extensions | Syncing personal extensions across machines | Must |
| `EXT-6` | Recover external checkouts explicitly | `ext add external` records the manifest entry only; when `ext check` or `doctor` reports `not recovered`, run the quoted `git clone … && git … checkout --detach <ref>` command it prints, then run `python3 <src>/install/loome.py install`. Update an external by removing and re-adding with the new `--ref` | Managing `external` extensions | Must |
| `EXT-7` | Verify after change | Run `python3 <loome>/install/loome.py ext check` (with `--repo <clone>` in a project) and fix any reported problems; note that project `user_extensions.deny` turns hooks/rules off automatically and warns for globally loaded skills/connectors | After every extension change | Must |
