# Subagent delegation

Source: workspace `modules/agent-delegation/docs/subagent-delegation.md` and the root `AGENTS.md` "主动使用 subagent" rule. Applies to every task an agent handles, not only requirement development: also design discussions, research, Q&A, troubleshooting and doc work.

Short form: on complex tasks, delegate actively and take back only summaries. When the user raises several unrelated groups of questions or comments at once, group them first and delegate per group; each group's details go into the requirement record (`<requirement>/` folder of the delivery workflow), or into `paths.process_records` (default `<state-root>/research/`) when there is no requirement. Delegating needs no confirmation each time; direct work is subject to IS-1 below. From the interactive main, real work goes to an independent session by default and small lookups to a subagent (see "Sessions by default, subagents for lookups"). Each delegate's model and effort follow [Model tiers](#model-tiers). The main agent consolidates, verifies and owns the delivery. This permission does not widen the task's scope or its permission for external actions.

## Interactive sessions

These checks take precedence over direct-work and parallelism defaults below. Identify the human-facing conversation and the assigned executor by their roles, including after a handoff or compaction. IS-1, IS-2 and IS-4 apply to attended sessions. Autopilot, scheduled and other headless runs are workers, and a bot follows its own harness's dispatch.

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| IS-1 | The interactive main handles HITL, quick Q&A, immediate replies, scoping, dispatch, brief evidence checks and reporting. Hand off work that would occupy it (including a single long command, investigation, measurement or review) and **every fix found in testing**, even a trivial one. Answer quick parts of mixed requests now. | Intake and follow-ups | Must-fix |
| IS-2 | Start an independent session by default, a subagent for small lookups. With no session tool, use a background subagent. Give it its role ("you are the executing session, do the work here"), scope, version/worktree, boundaries, checks and return path. Record the worker handle per SF-2 (delegated), acknowledge and return control immediately. No synchronous wait, polling loop or inline repair. Resume on a result or user request. Verify key evidence before claiming success, sending lengthy verification out too. | Dispatch and return | Must-fix |
| IS-3 | A worker executes its own assignment through checks and reports proof or a concrete gate. Never recursively delegate the assignment. A session opened with a dispatch brief stays the worker, also when the user writes in it. It sends lookups and its own independent review to subagents and continues through authorized delivery. Needs it cannot dispatch go back to the coordinator. Preserve scope, permissions, quotas and single-writer isolation. A user pause or denied effect applies to all workers. | Worker and coordinator | Must-fix |
| IS-4 | If no authorized asynchronous executor can start, try an allowed alternative, then record pending scope, blocker and resume condition per SF-2 (pending_dispatch). Report it promptly, keep answering, and retry on availability. Never imply a start, silently switch to synchronous execution or bypass a gate. | Dispatch unavailable | Must-fix |

## Use subagents for complex tasks

On complex tasks, use subagents actively without waiting for the user to ask: keep exploration and intermediate output in the subagent's context and reduce what occupies the main agent's context window. The point is not to avoid running out of context (Claude Code's docs say that rarely happens now), but to keep long output from staying in the main agent's context on every later turn, where it disturbs judgement and adds cost.

Sources (read 2026-11-06): [Claude Code Best practices](https://code.claude.com/docs/en/best-practices#know-what-subagents-cost) (long output stays out of the main session, return short summaries, extra token cost), [Claude Code Subagents](https://code.claude.com/docs/en/sub-agents) (when to use a subagent and when to stay in the main session), [Anthropic Effective context engineering](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents) (the main agent keeps the plan, subagents return condensed summaries, commonly 1,000–2,000 tokens), [OpenAI Codex Subagents](https://learn.chatgpt.com/docs/agent-configuration/subagents) (context pollution and context rot, the main agent's duties, care with parallel writes), [Cognition Multi-Agents: What's Actually Working](https://cognition.com/blog/multi-agents-working) (keep writes single-threaded). The strength "must use actively" and the test for a complex task are local additions.

A task is complex when any of these holds: it needs searching across several directories or repos, or reading many files, docs or web pages; it produces a lot of logs, test output or API responses; it splits into several independent subtasks.

| Give to a subagent | The main agent keeps |
|---|---|
| Wide searches and code reading, research, log and failing-test analysis, verification per scenario, independent review, well-scoped implementation tasks | Understanding the requirement, design decisions, talking with the user, splitting the task, verifying results and the final report |

Outside IS-1, the main agent does the work itself when a few tool calls finish it, the target location is known, it needs frequent back-and-forth with the user, or the steps depend heavily on the main session's context. Delegate independent subtasks when running them in parallel clearly improves speed or quality; otherwise the main agent weighs token use against coordination cost.

## Sessions by default, subagents for lookups

From the interactive main, real work (development, fixes, test runs, long research, troubleshooting or review) runs in an independent session by default, which the user can open, watch and steer. This is loome's default (decision D-c6ec2b3e), so do not ask in chat per task. It does not by itself prove that the current user asked for a session.

- **Lookups:** a small read-only question whose answer the conversation needs now goes to a subagent. An executing session also uses subagents for its own lookups and parallel pieces, not further sessions.
- **Fallback:** when the host has no session tool, or the tool reports that it cannot start one here, use a background subagent and say so.
- **Host confirmation still applies.** Tell the host truthfully who initiated a session: user-asked only when this user's own words ask for work in separate sessions (here, in their personal rules, or in a recorded decision of theirs, as D-c6ec2b3e is for its author). Otherwise use the host's offer or proposal. When the host shows a card for a new session, the work waits for it (IS-4, `pending_dispatch`). Do not also start the same work in a subagent, and when the user declines the card do not run it another way.
- One session per independent task. Keep related pieces together, and when several are wanted start them in one turn.

## Parallelism setting

How much independent work runs at the same time is a setting, `parallelism`, so a user or project that wants fewer concurrent agents (cost, rate limits, a host without subagents) can turn it down. The session-start hook states the value in force. It is read from `parallelism` in the user install's `config/loome.json` (`~/.loome/config/loome.json`, the user's own choice), then from the project's committed `.loome/config/loome.json` (or, in a mapped business repo, its project's); the first valid value wins, and without one it is `max`.

| Value | What the agent does |
|---|---|
| `max` (default) | Split every task into its independent pieces (research topics, code pieces whose writable files do not overlap, reviews, verification per scenario) and run them at once: independent tool calls in one turn, one subagent per piece sent together, and separate sessions or worktrees for independent tasks where the host supports them. Pieces that depend on each other stay in order. |
| `conservative` | Run pieces in parallel only when they are clearly independent and each is large enough to repay the coordination (several files or sources each); otherwise one at a time. Independent read-only tool calls may still go in one turn. |
| `off` | Sequential: one tool call, one subagent and one session at a time. Delegating a complex piece to a single subagent, as above, still applies. |

The setting changes only how much runs at once. It does not widen the task's scope, lift the write-ownership rules below, or override a project's own limit on parallel worktrees.

### Parallel browser verification and reviews

When `parallelism` is `max`, agents frequently serialize browser checks (by reusing one browser session across unrelated pages) and multi-repo reviews (by sending all repos to one reviewer). Apply every applicable check below:

When: `E` execution, `R` review.

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| PAR-1 | **Parallel test-runner workers for automated browser E2E:** automated browser or E2E suites split independent specs/surfaces across parallel test-runner workers rather than running one sequential shell chain or driving an interactive browser step by step. | E, R | Must-fix |
| PAR-2 | **One browser subagent/session per independent surface or flow:** interactive or visual checks covering two or more independent surfaces, apps, or scenarios (for example admin, app, and mini-program previews) launch one parallel browser subagent/session per surface in a single turn with direct URLs or deep links, rather than sending a multi-surface checklist to one reused session. Reuse an existing session only for a single-surface follow-up or final user handoff. | E, R | Must-fix |
| PAR-3 | **No concurrent calls to stateful single-instance browser tools:** if a browser automation tool shares a single active page/tab selection across callers, never invoke it concurrently from parallel subagents; either use isolated parallel browser workers/subagents for parallel verification, or serialize calls to that stateful tool. | E, R | Must-fix |
| PAR-4 | **Fan-out independent reviews:** reviews spanning multiple repositories or distinct review dimensions dispatch one independent reviewer per repository or dimension in parallel rather than bundling all repositories into one sequential reviewer. | E, R | Must-fix |

Under `conservative`, apply `PAR-1`..`PAR-4` when each slice is large enough to repay coordination; under `off`, run sequentially while still keeping `PAR-3` (no shared-state races).

### Worktrees for concurrent edits

Whenever several tasks or sessions write to the same repository at the same time — or whenever another task already has uncommitted/staged edits or an active branch in the shared checkout — isolate each editing task in its own git worktree instead of editing the shared checkout in place (this applies under every `parallelism` setting, including `off`, whenever another task is already active in the repo):

- **Create a dedicated worktree** on its own branch: `git -C <repo> worktree add -b <branch> <path> <base>`, placing `<path>` outside the shared checkout (following the repo's worktree location convention, e.g. a sibling `<repo>-worktrees/` directory). Read-only work (reading, searching, `git log`/`diff`) needs no worktree.
- **Keep the shared checkout untouched:** never edit, reset, checkout, or pop stashes in a shared checkout that another task is using. If the shared checkout's `main` is dirty when you are ready to integrate, leave it untouched and integrate from the worktree per the repo's merge and push policy (`asking-the-user.md` and `development-process.md`): rebase onto `origin/main` and push (never forced) where pushing `main` is permitted, integrate and auto-push via the personal main branch (`delivery.py personal-main sync --repo <repo>`) in repos whose `main` is shared or controlled, or keep the branch ready in the worktree until the shared checkout is clean or pushing is approved.
- **Clean up when done:** after your branch is merged, verify no unique commits or uncommitted edits remain (`git rev-list --count <base>..<branch>` is 0 and `git status --porcelain` is empty), then remove the worktree and branch with `git worktree remove <path>` and `git branch -d <branch>`, both without `--force`: git refuses a dirty worktree and an unmerged branch, and that refusal is the safety check (see `shell-commands.md`, "Git cleanup and experiments").
- **Large requirement splits** (multiple child agents integrating into one feature branch) follow the stricter rules in `parallel-development.md` of the `following-development-process` skill (non-overlapping writable-file lists, child branch naming, manual `git worktree add`, one-at-a-time merges).

## Delegation requirements

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| SF-2 | The delegating owner registers the task first, passes its exact issue ref and the user's limits, and stays responsible for collecting findings, repair, review and repeat verification under `following-development-process`. A report-only brief leaves an active repair owner unless the user limited the entire scope to a report. | Development and test delegates, including separate sessions | Must-fix |

- State the merge authority the rules give for this repo ([asking-the-user.md](asking-the-user.md)): a verified branch into `main` only in repos the user controls, loome's own through `self-apply`, safety paths included, elsewhere only `personal-main sync`. Withhold it only when the user did. A brief that says "no merge" on the sender's own caution leaves finished work parked. Before dispatching, collect the approvals the whole task will need and ask the user once (`HITL-10`); the brief quotes the answer verbatim, says where it was given, and names what it covers.
- State the goal, scope, decisions already made, directions already ruled out and what to return, so the subagent does not re-derive them. Prepare the context for an independent review as the project's review process says (the `reviewing-changes` skill).
- Set each delegate's model and effort as [Model tiers](#model-tiers) says.
- Return only conclusions, key locations (`file:line`) and evidence paths, not raw output; aim for 1,000–2,000 tokens. When there is more, write it to a file and return the path and a summary.
- Run read-only tasks in parallel as the parallelism setting above allows. When several agents write, file ownership follows the project's coordination convention; without one, only one agent writes a given file at a time. When requirement development needs parallel writes, split by worktree and writable-file list, as in the parallel-development reference of the `following-development-process` skill.
- The main agent does not repeat reading a subagent has already done; it reads only the key evidence that affects the conclusion. A subagent's report is not verification.
- When a development subagent finds the page organisation deviating from the PRD or design, no design basis, or a contract that is not enough, it writes the case into the improvement-proposal table in the tech design's UI chapter, marked "found during development" (开发中发现), and keeps developing; its report lists the new entry numbers. Writing "tentative" (暂定) in a report does not count as reporting it; the main agent's consolidation counts only that table and checks that every "tentative" in reports is in it. A report that "a stage is complete" attaches the output of `check_gate.py` (stages and evidence of the `development-workflow` skill); without a `PASS` output it is not complete. See "Deviating from the design, and contracts that are not enough" in the development-process reference of the `following-development-process` skill.

## Model tiers

The dispatcher sets the model for every delegate, subagent or session, and also sets the effort wherever the host's tool accepts it: this is an explicit instruction to do so. A user-level rule (`~/.loome/user/rules/`) or the user's explicit instruction overrides any row or check here, review tiers included: it may put a review Agent on a lower model or effort than its table row or its review document suggests (owner-approved, D-c57c7328). Names are Claude tiers; other hosts use the matching tier.

| Task | Model, effort |
|---|---|
| Finding files, reading code, extracting from logs | `haiku`, or `sonnet` low |
| Implementing from a clear list, running tests, manual or browser testing, syncing branches | `sonnet` medium |
| Other implementation, bug fixes, adding tests, and any task no other row lists | `sonnet` medium |
| Routine code review | `sonnet` high |
| Review touching permissions, money, orders, data migration, or loome's own guard, review-gate or merge-path code; debugging with unknown root cause; solution design | `opus` high |

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| MT-1 | A problem `sonnet` failed twice, or says it is unsure about, goes to `opus` with what has been ruled out. | Delegate fails or is unsure | Must-fix |
| MT-2 | `sonnet` implements and `opus` verifies by reading the diff and key files, without redoing the work. | Verifying high-risk changes (those the `opus` row's review lists) | Must-fix |
| MT-3 | A review Agent runs on the higher of the tier its review document suggests (`reviewing-changes`, "Review documents and trigger conditions") and its table row; when "Strongest" wins, the effort is high. | Dispatching a review that has a suggested tier | Must-fix |

MT-2 checks an implementation. The verification Agents that confirm review findings are not covered by MT-2 or MT-3: their tier follows "Model tiers" in the review process of the `reviewing-changes` skill.

## Several unrelated questions at once

In discussions such as a large requirement's design, the user often comments paragraph by paragraph on a long reply, or asks many questions at once that belong to different topics. Looking each one up in the main session piles every topic's material into the main agent's context; delegating per group runs in parallel and keeps each group's research from interfering with the others.

When it applies: the questions fall into two or more groups, and at least two groups each need their own research. Answer directly only within IS-1, even for one group.

1. **The main agent groups them.** Merge by shared premises, material or decisions; questions that depend on each other go in the same group. When several groups share a premise but need separate research, the main agent settles the premise first and writes it into each group's brief; a premise that needs the user's decision is asked first.
2. **Dispatch, and answer in place.** Each group that needs research gets one subagent (an independent session when the research is long), sent in parallel; it changes no file other than its group's detail file. The number follows complexity, generally no more than 5; with many questions, merge similar groups instead of opening one per question. Without waiting, the main agent answers the groups that need no research and lists the groups that depend on the user's decisions as open points to ask.
3. **The brief** follows the delegation requirements above, and also gives the group's original questions verbatim, the shared premises already settled, the path of this group's detail file (different for each group), and "point out gaps when the material is insufficient; do not guess".
4. **Return and write to disk.** Each group returns conclusions, where the evidence is, and the points that need the user's confirmation. In this scenario every group's details are written to a file so the user can drill down per group: in the project's git-ignored process directory (`paths.process_records`, default `<state-root>/research/`, or the requirement record), returning the path and a summary.
5. **The main agent consolidates.** First check the groups' conclusions against each other for conflicts, then answer the user's original questions one by one in their order, saying which group each answer came from and linking that group's detail file.

Sources (read 2026-11-12): [Anthropic multi-agent research system](https://www.anthropic.com/engineering/multi-agent-research-system) (the main agent splits the work, the number follows complexity, the four elements of a brief, results stored outside and only references returned), [Building effective agents](https://www.anthropic.com/engineering/building-effective-agents) (parallel sections need independent subtasks), [Claude Code Agent teams](https://code.claude.com/docs/en/agent-teams) (start with 3–5), [Cognition Multi-Agents: What's Actually Working](https://cognition.com/blog/multi-agents-working) (point out gaps when material is insufficient). "Answer simple groups in place while waiting", "answer in the order of the original questions" and where details are written are local additions.
