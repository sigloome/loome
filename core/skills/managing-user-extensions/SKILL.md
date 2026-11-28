---
name: managing-user-extensions
description: Use when a user wants to add, list, turn off, update or remove their own skill, hook, rule, MCP connector or an add-on from someone's git repo, so it is kept in their own loome config and follows them to other machines; also when doctor reports a missing external extension or an extension clash.
metadata:
  loome-kind: loome
---

# Managing a user's own extensions

Every loome user, not only the owner, can plug in their own add-ons. They live in that user's env repo (the person layer), never in a project repo, so colleagues never get them. The design and its reasons are in loome `docs/decisions.md` under "2026-11-28 (user extensions …)"; the format is in `install/README.md`, "User extensions".

`<loome>` below is the user install, `~/.loome/`; `<src>` is a loome source checkout. `list` and `check` also run from `<loome>/install/loome.py`. The other commands need `<src>`, like restore.

## Pick the kind

| The user has | Kind | Add with |
| --- | --- | --- |
| A skill directory with `SKILL.md` (a "command" is a skill too) | `skill` | `ext add skill NAME --from DIR` |
| A script to run on a host event | `hook` | `ext add hook NAME --from FILE --event EVENT [--matcher RE]` |
| A short always-on rule or practice (Markdown) | `rule` | `ext add rule NAME --from FILE.md` |
| An MCP server | `connector` | `ext add connector NAME --server '<JSON>'` |
| Any of the above maintained in someone else's git repo | `external` | `ext add external NAME --git URL --ref COMMIT [--path SUBDIR] [--of skill\|rule]` |

- Events: `session_start`, `pre_tool_use`, `post_tool_use`, `user_prompt_submit`, `stop`, `session_end`.
- `--hosts claude-code,codex` limits where it shows up. Leave it out for all hosts.
- Secrets are names only. In a connector, write `{"secret": "NAME"}`. The value goes in `~/.loome/secrets.env` or a configured store, never in the env repo.
- A hook keeps its state in `$LOOME_EXT_STATE`, never next to its script. Restore replaces `~/.loome/user/` as a whole.

## Steps

1. Run `python3 <loome>/install/loome.py ext list` to see what exists. For an existing extension, use `enable`, `disable` or `remove` instead of adding it again.
2. Choose a lower-case name that is not a loome skill or hook. `ext add` refuses a clash.
3. Run the `ext add …` command from `<src>`.
   - Pass `--person <env repo checkout>` the first time. Later runs reuse the one the last restore used.
   - The command writes the content and the `extensions.json` entry into the env repo, then lands and renders them on this machine (a restore of the last environment).
   - Exit 3 means only that a secret is missing. Tell the user its name.
4. Commit and push the env repo: that is what makes the change portable. Ask before pushing if the repo is shared.
5. Run `python3 <loome>/install/loome.py ext check` (add `--repo <clone>` for a project) and fix the problems it reports.

## External extensions

loome records an external but does not install it. When `ext check` or doctor says `not recovered`, run the `git clone … && git … checkout --detach <ref>` command it prints. Then run `python3 <src>/install/loome.py install` to link it. To update one, re-add it with the new `--ref` after `ext remove`.

## Things that look wrong but are expected

- A project can deny extensions in its `.loome/config/loome.json` (`user_extensions.deny`, by name or `kind:<kind>`).
  - Hooks and rules switch off by themselves there.
  - Skills and connectors are still loaded by the host, and doctor warns about them. Disable them while working in that project if the user agrees.
- If a project has a skill with the same name, the host picks one. Rename the user's extension.
- The `bot` environment leaves every personal extension out.
- If restore refuses because `~/.loome/user/` "was changed after the last restore", someone edited the landed copy. Copy those files into the env repo (or use `ext add --from`), then run restore again.
