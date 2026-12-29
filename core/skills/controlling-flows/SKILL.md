---
name: controlling-flows
description: Use when an agent needs to read or control loome flows with the CLI - get an overview or status of intake, iterations, runs, HITL questions, leases and quota; list, show, triage or answer HITL questions and pending-decision queues; send a message to, stop or retry a run; start work on an intake item; accept or send back a ready branch; or find the workbench view ("看一下现在的流程", "有哪些 run 在跑", "回答这个 HITL", "待决策里有哪些不用管", "梳理需要我答的 HITL", "停掉这个 run", "给这条 intake 开工", "验收这个分支", "what is running", "show the flow status", "answer the pending question", "triage open HITL items"). Not for recording or triaging requests (use triaging-intake) or for running the development phases (use following-development-process).
metadata:
  loome-kind: loome
---

# Controlling flows

loome is the core of the flow; the CLI plus this skill let any agent host read and control flows. The workbench is only a read-only view of the same data and controls nothing.

`<loome>` is the install in use: `.loome` at the repo root when `.loome/install-ledger.json` exists there, otherwise `~/.loome`. Every command below is `python3 -B <loome>/core/delivery-workflow/delivery.py <args>`, run as one plain command with that full prefix (no `cd`, shell variables, loops, pipes or redirects). Output is a JSON envelope `{"ok","data","schema","warnings"}`; `hitl list` and `autopilot status` also accept `--json`, which changes nothing. Run `<command> --help` for exact flags. The table omits the `python3 -B <loome>/core/delivery-workflow/delivery.py` prefix.

## Commands

Read commands are safe to run any time. Write commands change shared state.

| Goal | Command | Writes |
| --- | --- | --- |
| Whole picture (work items, runs, HITL, leases, quota, admission) | `status` | no |
| Interactive work by work item, remaining checks, failure or retest, gate and session | `status` under `session_work_items`, `stops lookup --session ID`, `stops report --work-item REF` | no |
| Hand off from the interactive owner without waiting | `stops progress REF --session S --stage delegated --evidence HANDLE`, or `pending_dispatch` with blocker and resume condition as evidence when no executor can start. On return renew with `stops track`. After 2 hours without a report, `stops watchdog` lists the owner again to check the executor. | yes, except with `--dry-run` |
| Register authorized work and record evidence | `stops track` and `stops progress` (`following-development-process` SF-1 through SF-5) | yes, except with `--dry-run` |
| Admission, slots, runs by status, open HITL | `autopilot status` | no |
| Work item queue / one item / next ready auto-start item | `work-item list [--view ready\|decide\|triage] [--status …] [--no-sync]`, `work-item show <ref>`, `work-item next` | local store sync only; add `--no-sync` for a pure read |
| Bugs declined automatically because they could not be reproduced, with what was tried | `work-item list --reason-code cannot_reproduce` (each row has `repro_attempt` and `reopen`, the command that reopens it for one more attempt) | as above |
| Reopen one with new information, or allow another repro attempt on an open bug | `work-item edit <ref> --review --note "<new information>" --by <who>` | yes |
| Work items, decisions | `data q --kind work_item\|decision --brief [--text … --parent <wi> --linked <wi> --limit N]`, `data get <ref> …`, `tasks <wi>` | no |
| Runs | `run list [--status … --limit N]` | no |
| HITL questions (open, or `--all`; `--grouped` collapses superseded H4 duplicates; `--include-notices` includes notices; output also returns `notices`, `h4_groups`, and separate `ops_recovery` `OR-…` system-recovery items) / one item | `hitl list [--all] [--grouped] [--include-notices]`, `hitl show <H-id>` | no |
| Preview or close stale notices and obsolete H6 run items (never H4 or work-item decisions) | `hitl sweep [--older-than-days N] [--notices] [--stale-runs] [--apply --by <who>]` (dry-run without `--apply`) | yes, only with `--apply` |
| Leases / quota | `lease status [resource]`, `quota status` | no |
| Workbench view | `workbench render` (writes the page and prints where; open it in a browser) | yes (the page only) |
| Branches per requirement: behind or ahead, pushed, session, waiting on | `branches overview` (also the 需求进度 block of the workbench page) | no |
| Classify ready runs (`ghost`, `merged`, `cancelled`, `undecided`) and archive settled ones | `branches reconcile [--apply]` (dry-run without `--apply`) | yes, only with `--apply` |
| Which local branches and worktrees can go | `branches plan --out DIR [--exclude-path D --exclude-branch G]`, outside a command sandbox: what it cannot see counts as in use | no (only DIR) |
| Remove a confirmed cleanup plan, or bring it back | `branches clean --plan DIR/plan.json --apply <plan id>` (without `--apply` a preview; the first `--apply` only asks the owner: answer `error.hitl`, then run it again); `branches restore <record id>`. Each tip is saved under `refs/loome/saved/branches/` first, and nothing is forced; ignored files such as installed packages are not saved | yes |
| Answer a HITL question (or all active H4 items under one root work item with `--group`) | `hitl answer <H-id> <choice> --by <who> [--text …]`, `hitl answer <ref-or-H4-id> <choice> --group --by <who> [--text …]` | yes |
| Send queued HITL items to their exits | `hitl flush` | yes |
| Message a run | `run send <run_id> --text <text>` | yes |
| Stop / retry a run | `run stop <run_id>`, `run retry <run_id>` | yes |
| Start work on a work item | `work-item start` and `work-item next` belong to `triaging-intake` (IN-8 to IN-10); once the item is ready/started, start or restart its agent run with `autopilot tick --work-item <ref>` | yes |
| Record the owner's verdict on a ready branch | `hitl list`, then `hitl answer <H-id> accept\|rework --by <who> [--text <why>]` on the item titled "Branch ready for <ref>". The item is informational: the answer only records the verdict and starts nothing. It opens when the review gate of an iteration the item is linked to is `required`, or when loome's own acceptance under `auto` was not clean (its body says why); a branch loome accepted gets no item and shows as "accepted by loome on review, not run or merged" in `autopilot status`. A branch of loome's own repository gets this item only when the tick's self-apply failed or its independent review was not clean (must-fix findings, or no usable verdict); its body says why and names the kept verdict under `<state-root>/autopilot/reviews/` (D-4ba728c7, D-2d0de44c) | yes |
| Answer the question of a `manual` run (H6) | `hitl show <H-id>`: `outcome` holds what the run says (`summary`, `done`, `left`, `needs` with ids, options and `recommended`, `error`; `structured: false` means only its last `message` is known); the body ends with the commits and files not in the repository. When it offers `answer and continue`: `hitl answer <H-id> "answer and continue" --by <who> --answer q1=<option or text> --answer q2=… [--text …]`; every question needs an answer, or `--text` covers the rest, and the next tick resumes the run in its folder with them. Otherwise `"save and remove"\|"keep folder"`. `save and remove` makes the next tick save the run folder's commits and uncommitted files under the private ref `refs/loome/saved/<run_id>` in the repository (nothing is pushed), verify it, and only then delete the folder; if the save fails (or a credential-looking file would be copied) the folder is kept and `autopilot status` shows `folder kept: <reason>`. `keep folder` removes nothing. Restore: `git -C <repo> branch restore/<run_id> refs/loome/saved/<run_id>`, then check it out (a worktree or `git switch`); the ref's tree is the folder's state, its parent is the folder's last commit. Ignored files are never saved, nor are earlier staged versions of files changed again, commits no branch or tag points to, and submodule contents (the question body says so). The saved ref stays local in the repository; it is never pushed. The secret check is best effort: it matches loome's credential path names and private-key blocks, and does not scan files over 1 MiB or PGP blocks, so look at the saved files before sharing the ref. | yes |

## Triaging noisy HITL / pending-decision queues

1. Cross-check live state with `hitl list --grouped` (+ `hitl show <H-id>`), `work-item list --view decide --no-sync`, `run list`, `branches overview`, and dry-run previews of `branches reconcile` and `hitl sweep --notices --stale-runs --older-than-days 0`.
2. Keep `ops_recovery` (`OR-…`, a separate system-recovery queue, not a pure status notice) distinct from human decisions. `hitl sweep` closes only stale notices and obsolete H6 run items — never H4 branch-verdict or work-item decisions (use `hitl answer <ref> <choice> --group --by <who>` for grouped H4 verdicts and `branches reconcile --apply` for settled ready runs).
3. Present the three buckets and wait for owner confirmation before any write (`CF-14`, `CF-5`, `CF-6`).

## Rubric

When: `R` reading, `W` writing or controlling, `A` always.

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| CF-1 | Every flow read and write goes through `delivery.py` commands as in the table; no store file, run row, lease file or HITL item is edited by hand, and no state is inferred from the workbench page. | A | Must-fix |
| CF-2 | Reading starts at `status` (or `autopilot status` when `status` is unavailable), then narrows with the specific list or show command; `--no-sync` is added to `work-item` reads, which otherwise sync the local store with other machines. | R | Suggestion |
| CF-3 | Records are named by `number` (`WI-…`, `D-…`, `H-…`, run id) in reports, and by `alias` only when there is no number. | A | Must-fix |
| CF-4 | Before a write command, the target is re-read (`run list`, `hitl show`, `work-item show`) and the write is made only if the current state still matches what the action assumes. | W | Must-fix |
| CF-5 | A HITL question is answered only with one of its own choices (or free text when it has none), with `--by` naming the real answerer (for a work-item question, `hitl show` gives the reason a decision is missing as `origin.blocked` and what an answer must add as `origin.inputs`); an agent answers for the owner only when the owner's words in this session decide it, and otherwise surfaces the question with a recommendation (hard HITL gates in `router.md`). | W | Must-fix |
| CF-6 | The verdict on a ready branch is recorded only on the owner's decision. Answering `accept` or `rework` only records it: it neither merges, pushes nor sends the branch back (the run is already finished). To actually rework, record `rework` with `--text` saying what to change, then start a new run for the work item with `autopilot tick --work-item <ref>`, and say so in the report; merging follows the normal merge gate. | W | Must-fix |
| CF-7 | `run stop`, `run retry` and `run send` name one run id read from `run list` in this session; stop is used only when the owner asked or the run is clearly stuck, and a run in `manual` status is not retried without first reading why. | W | Must-fix |
| CF-8 | Starting work on a work item follows `triaging-intake` (IN-8 to IN-10: ready, bug has a reproduction, no open trigger or unresolved `depends_on`; `work-item start` promotes or creates a child `work_item`); this skill only adds the run: `autopilot tick --work-item <ref>`, not hand-assembled `run start` calls. | W | Must-fix |
| CF-9 | `hitl flush` and `autopilot tick` run only when the owner asked or the project's automation does so; they send items outward and start work, so they are not used to "refresh" a view. | W | Must-fix |
| CF-10 | The report after a write names the command run, the record it touched and the resulting state (read back), not just that it ran. | W | Suggestion |
| CF-11 | A `manual` run's H6 question is answered `save and remove` only when the owner chose to delete the folder; when `autopilot status` shows `folder kept: <reason>`, the cause (for example a credential-looking file) is dealt with by hand before anything removes the folder, and the report names the saved ref or the kept reason. A run folder is never deleted by hand while `autopilot status` shows no saved ref and the folder holds uncommitted or unbrought-back work. | W | Must-fix |
| CF-12 | The questions of a stopped run are put to the owner one by one in plain words, with their options and the run's recommendation named as the run's; a recommendation is sent as the answer only when the owner chose it, and an answer is never treated as approval for a push, release, deletion, credential use or other gated effect. | W | Must-fix |
| CF-13 | `branches clean --apply` opens a HITL question first and removes nothing until it is answered. The owner sees the list; `清理` is sent as the answer only when the owner chose it for that list. A `skipped` or `failed` item is reported with its reason and never removed by hand or by force. | W | Must-fix |
| CF-14 | When summarizing or triaging open HITL or pending-decision queues, live state (`hitl list --grouped`/`hitl show`, `work-item list --view decide --no-sync`, `run list`/`branches overview`, dry-run `branches reconcile`/`hitl sweep`) is cross-checked and items are split into three buckets — needs owner decision (grouped by project/work-item label with recommendation and choices), safe to auto-close/stale (proposed batch cleanup via `hitl sweep --apply`, `branches reconcile --apply`, or `hitl answer --group`), and FYI / system-recovery (`notices` and separate `ops_recovery` `OR-…` items kept distinct and out of the required-answer list) — and no answer, sweep, or reconcile `--apply` runs until the owner confirms. | A | Must-fix |
