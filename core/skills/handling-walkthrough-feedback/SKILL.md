---
name: handling-walkthrough-feedback
description: Use when the user tries out work that is still in development and sends back several remarks at once, mixing questions, bugs, change requests or unclear points, or sends the next round after fixes ("走查反馈", "我走查了一遍，有这些问题", "验收发现几个问题", "feedback from my walkthrough"). Splits the message, answers questions first, fixes bugs in the background on the feature branch under the same requirement, and reports per round. Not for a single remark, for requests about work that has not started or for production problems (use triaging-intake), for design discussion, or for code review comments.
metadata:
  loome-kind: loome
---

# Handling walkthrough feedback

One message, several kinds of remark. The user wants questions answered at once, clear bugs fixed without being asked, everything else asked once, and all of it kept under the requirement they walked through (D-bf1b351c). This skill covers the round; how to fix, test, review and accept stays with `following-development-process`.

`<loome>` is the install in use (`.loome` at the repo root when `.loome/install-ledger.json` exists there, otherwise `~/.loome`). Run each command below as one plain command with the prefix `python3 -B <loome>/core/delivery-workflow/delivery.py`.

## The round

1. **List.** Find the requirement's iteration and the branch and commit the user walked through. Number every remark, give it one kind, and send the list, with the answers already known.
2. **Answer** the other questions as each answer is found.
3. **Record** each bug as a task of the iteration and **fix** in the background, at the same time as step 2.
4. **Ask** once about every change and unclear item.
5. **Report** the round item by item. Items the user rejects form the next round.

| Kind | Is | Goes to |
| --- | --- | --- |
| question | asks how or why something is, wants no change | an answer |
| bug | differs from the requirement, the design, a recorded decision or plainly working behaviour | a task, fixed without asking |
| change | the work does what was agreed and the user now wants something else, however small | the question batch; once confirmed, a task (`work_type=improvement`) fixed in the same round when it fits, else an intake item |
| unclear | two readings lead to different work, or the place cannot be found | the question batch, after looking for the answer first |

List format, in the user's language: `<n>. [kind] <what you understood> → <what happens next>`.

## Commands

- Parent work item: `data q --kind work_item --brief --text <word>`, then `data get <alias>` for its full `id` and `project`, which the child task needs.
- Bug task: write `{"walkthrough_round": <N>, "base_branch": "<feature branch>", "user_words": "<the part of the remark about this bug, verbatim>"}` to a file under `<state-root>/tmp/`, then `data add work_item --type bug --visibility shared --title "<symptom>" --project <project> --parent <full work_item id> --status in_progress --repo <repo> --data @<file>`. The file keeps the user's words out of the shell. Shared `work_item`s are project records: replace real personal data in the words with a placeholder.
- Status: fixed, reviewed and merged into the feature branch `data update <task> --status verifying`; accepted `--status done`; rejected `--status in_progress --set walkthrough_round=<N+1>`; not a bug after all, or not reproducible and dropped by the user, `--status cancelled --set reason="<why>"`.
- The round's tasks: `tasks <work-item>` lists all of them; read `status` for the open ones.
- Later work: `work-item add … --kind feature --derived-from <work-item>` (`triaging-intake`).

## Rubric

When: `L` listing, `F` fixing, `R` reporting, `A` always.

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| WF-1 | Every remark in the message appears in the list, with its own number; a sentence holding a question and a bug is two items, and numbers the user gave are kept (`3a`, `3b`). | L | Must-fix |
| WF-2 | The list is sent before any fix starts and does not wait for confirmation; it says the user can correct a kind at any time. A correction moves only that item. | L | Must-fix |
| WF-3 | Questions are answered as soon as each answer is known, never after waiting for a fix, with the evidence checked (code, record or running app). A defect found while answering becomes a new bug item, or is added to the item already about it. | A | Must-fix |
| WF-4 | Each bug is a task under the walked-through iteration with the fields above; no separate iteration and no issue on an outside platform is created for it. When the work has no iteration, the list is kept in `paths.process_records` (default `<state-root>/research/`), checks take their source as `FB-2` says for chat feedback, and the report says so. | L | Must-fix |
| WF-5 | Fixes start from the commit the user walked through or a later one on the same feature branch, never from the default branch, on a round branch `<feature branch>--walk<N>` in its own worktree. When the walked version has uncommitted changes, this session's own are committed first by the normal process; anyone else's are applied to the round worktree as a patch, kept out of the fix commits, and the round branch stays unmerged and reported until their owner has committed them, then is tested again; a bug on the same lines as their changes waits for the owner. | F | Must-fix |
| WF-6 | One writer per repo works through that repo's bugs in order; different repos run in parallel as the `parallelism` setting allows. Apply `<loome>/core/rules/delegation.md` (IS-1..4) even to one small fix. Return control without waiting. | F | Must-fix |
| WF-7 | Before a bug is fixed, its root cause and the chosen fix (with the reason no alternative was compared, when none was) are on its task as `root_cause` and `fix_decision`. Page and API timing follows `<loome>/core/delivery-workflow/docs/speed-rubric.md`. The fix follows `FB-1` to `FB-3` and `SP-F`, with the task as the check's source. The writer checks `test run` before the fix. If unavailable, run tests directly and record both runs with `test record`. | F | Must-fix |
| WF-8 | Every change and unclear item is asked in one batch, each with a recommendation, and blocks only itself. An agreed rule in the requirement text counts as a recorded decision: a change against one names it. Nothing is asked that the code, the requirement or a recorded decision answers. | A | Must-fix |
| WF-9 | After independent review has cleared its must-fix items, the round branch is merged into the local feature branch and its worktree and branch are removed. Pushing, merging to a shared branch, deploying and replying to other people keep their own gates. | F | Must-fix |
| WF-10 | The round report lists every number from the list with one outcome: answered, fixed (with its evidence), waiting for the user, not reproduced (with what was tried), or moved to intake. It names the version to look at. Who accepts follows the review gate (`<loome>/core/delivery-workflow/docs/stages.md`); a task is `done` only after that acceptance. A walked-through autopilot branch also gets its verdict recorded (`controlling-flows`, CF-6). | R | Must-fix |
| WF-11 | Rejected items and new remarks start the next round without a new go-ahead. A rejected item's `root_cause` is checked again before the next fix. | R | Must-fix |
| WF-12 | The report ends with the counts that show whether this works: items, items the user re-classified or found missing, and the time from the message to the first answer and to the last fix. | R | Suggestion |
