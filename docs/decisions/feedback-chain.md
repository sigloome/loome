# Decisions: Automatic feedback chain

Part of the [decision record](../decisions.md), which states how decisions are recorded and indexes every section. Newest first. Split out of [delivery-workflow.md](delivery-workflow.md) on 2026-12-03 to keep both files within their size budget.

## 2026-12-03 (feedback signals and implementation follow the configured agents)

Labels: type=product, scope=loome

Extends "2026-12-03 (feedback reconcile also runs after a task finishes, and notifies the owner)".

- **Signals:** session transcripts are read only from the hosts of the enabled scheduling pools (the user's configured agents, for example Claude and Antigravity), so a newly configured agent joins the feedback chain with no extra step; override with `delivery.pipeline.signals.hosts`. With no pools configured, every discovered adapter is read. `pipeline status` shows the effective hosts.
- **Backfill:** `feedback reconcile --since-days N` scans further back once (default stays `window_days`); grouping thresholds are unchanged.
- **Execution:** implementation derived from feedback is dispatched through `run start` (pool chosen by quota across the enabled agents) and its review runs on a different host; `reconciling-feedback` stays the coordinator and nothing leaves without confirmation.

- 〔Agent's reading, to be confirmed by the user〕 Dispatching feedback-derived, write-enabled implement and review runs to the person's own configured scheduling pools (for example agy) is not "sending outside" under RC-5, based on the user's words below ("要包括配置的所有的 agents … 和多 agents 的配置联动"). The brief must be redacted (no raw transcript text, no secrets); that is a rubric obligation in `reconciling-feedback`, not enforced by code. With `balancing.enabled` false (the default) runs stay on the primary pool.

### 用户原话

> 完成后安装应用，然后把最近几周的会话都扫描一下，然后按照约定好的方案执行
> 注意：要包括配置的所有的 agents，具体来说我这边要涉及 claude 和 agy，这个也应该自动写进流程并且和多 agents 的配置联动

## 2026-12-03 (feedback reconcile also runs after a task finishes, and notifies the owner)

Labels: type=product, scope=loome

Updates the reconcile trigger in "2026-12-01 (automatic feedback chain: default agent cronjob trigger and rollout)": the daily agent cronjob stays the default trigger, but its digest sat in a session nobody read, so nothing was acted on.

- **Completion trigger:** reconcile also runs after an agent finishes a turn (the `stop` hook `feedback-trigger`), in the background and debounced per project (one run at a time, none within `delivery.pipeline.trigger.min_interval_minutes`, default 30, of the last start). It is skipped where the feedback chain is silent (no project config, no stage in `suggest`/`enforce`, sessions consent off, bot or cloud).
- **Notification:** a reconcile run started with `--notify`, and a digest pushed with `feedback notify --body-file`, reach the owner as one owner-only HITL notice through the existing outlets (G1 to G4 apply); `--notify` opens a notice only for actionable items not notified before, so a repeat run is silent.
- **Not part of this change:** raising the intake and regression stages to `suggest` (stage modes and presets are unchanged).

### 用户原话

> 除了自动跑，还要在任务完成后自动触发，保证能及时反馈，避免用户忘记
> 然后按你的建议做

## 2026-12-01 (automatic feedback chain: default agent cronjob trigger and rollout)

Labels: type=product, scope=loome

Follows [docs/design/automatic-feedback-chain.md](../design/automatic-feedback-chain.md) (§6, §12 Step 10) and updates the reconcile trigger default from "2026-11-30 (automatic feedback chain: the user's answers)" below.

- **Sequence:** finish Steps 7–10 first (checks in review/merge, `feedback draft`/`send`, Antigravity telemetry, rollout & scheduling), then design the Phase 2 closed-loop artifact-drafting flow (auto-PR drafts for skills/rules/bench from recurring feedback).
- **Rollout:** enable `standard@1` in both `loome` (`dev/loome-project.json`) and `loome-workspace` (`.loome/config/project.json`), plus `delivery.pipeline.sessions: true` in the owner's personal `local.json`.
- **Default reconcile trigger:** use an **agent cronjob** (host scheduled task / scheduled agent session) by default, configured with a prompt (no OS `launchd`/`cron` required by default). Users can choose or change the trigger during `loome init` or later via `reconciling-feedback`; for the owner, configure it to run daily in Claude.

### 用户原话

> A1: (Recommended) Finish Steps 7–10 first (checks in review/merge, feedback draft/send, Antigravity telemetry, enable & schedule), then design the auto-PR/skill/bench loop as Phase 2
> A2: (Recommended) Enable standard@1 in both loome and loome-workspace, plus sessions: true in my personal local.json
> A3: use cronjob in agents by default, and this can be set in when user init it or want to change it, with a prompt is sufficient, and for me, do it in claude daily

## 2026-11-30 (automatic feedback chain: the open design questions)

The user's answers to §11 of [docs/design/automatic-feedback-chain.md](../design/automatic-feedback-chain.md). Q3 was answered first; the user then asked what Q1, Q2 and Q4 mean, the agent explained them, and the user accepted the recommendations.

- **Q3: checks with a large reach can need a person's approval, and that requirement is optional.** Guards on permissions, hooks or always-on rules, and checks scoped to a whole repo, several repos or loome itself, need a person's approval before they become active; path-level checks need only the independent review agent. 〔Agent's reading of "it's optional": the person-approval step is on by default and a project can switch it off in `delivery.pipeline`; with it off, the independent review agent alone approves every check.〕

- **Q1: probation thresholds.** A check is proposed for a lower mode, a rewrite or retirement when more than 10% of its hits are ignored over at least 10 hits, or when it has been unused for 90 days (not selected for any change, so a check that runs and passes counts as used). These are starting values. The check is only proposed, never changed automatically.
- **Q2: under `merge_check: enforce` only, a `test` check needs a passing `testrun` recorded at the head commit of the change being merged** (red-then-green for a bug). This narrows "2026-11-28 (tests as the definition of done: the user's answers)", "no mechanical gate on test runs", for projects that opt into enforce. `minimal` and `standard` keep that decision unchanged.
- **Q4: loome's own repo uses `standard@1`.** A move to `full@1` is considered once checks have about a month of hit data.
- **Who builds it: Antigravity desktop.** 〔Agent's reading: "agy desktop" is the Antigravity desktop app, not the `agy` CLI.〕 The migration steps are implemented there, following loome's AGENTS.md (tests, independent review, `dev/check.sh` before merge). 〔Agent's reading: this session hands over a brief and starts the work there; it does not implement the steps itself.〕

### 用户原话

Q3, asked as "checks that change permissions, hooks or always-on rules, or that cover a whole repo, several repos or loome itself, also need a person's approval. Path-level checks need only the review agent. I recommend yes.":

> sure, but it's optional

Q1, Q2 and Q4, after the agent explained them (Q1: what probation is and its thresholds; Q2: under enforce only, a recorded passing test run instead of the review's word, and why; Q4: what the presets mean, recommending `standard@1` for loome's own repo) and asked "Do you accept the recommendations for Q1, Q2 and Q4, or for Q2 should test checks keep accepting the review's word?":

> accept them and let agy desktop implement them

## 2026-11-30 (automatic feedback chain: opt-in per stage)

Labels: type=product, scope=loome

Answers the doubt left open in "automatic feedback chain: the user's answers" below ("generally agree, but I'm hesitate on its extensibility"). 〔Agent's reading of that doubt: other users must be able to take part of the chain, or none of it, without being forced into the whole flow.〕 Research: the workspace's `local/research/auto-feedback-pipeline/R5-opt-in-adoption.md`. Design: [docs/design/automatic-feedback-chain.md](../design/automatic-feedback-chain.md).

- **The chain is opt-in per stage.** Each stage has a mode: `off`, `observe`, `suggest` or `enforce`. `enforce` applies only to work created after it was turned on.
- **Presets** `minimal`, `standard` and `full`, versioned (for example `standard@1`), so a preset's meaning never changes under a project that pinned it.
- **Stage contracts**: each stage states what it reads and what it writes, so a user's own tool can replace a stage.
- **The team's choice lives in `.loome/config/project.json`, key `delivery.pipeline`.** Only the project may set `enforce`; personal config may only tighten, never loosen. 〔Agent's reading: a person may raise a stage on their own machine up to `suggest`, never lower one the project set.〕 There is no personal exception to "only tighten".
- **A stage that is off is silent**: no notices, no prompts, no records.
- **No config means `minimal`.**
- **A single check may have its own mode**, so a noisy check can run on probation. 〔Agent's reading: a check's mode may only be below its stage's.〕
- **Feedback issues** (confirms the agent's reading in the section below): the default destination is the GitLab or GitHub project the harness is cloned from, and every issue is a draft a person confirms before it is sent.

### 用户原话

Asked as one question: "Automatic feedback chain (signals → intake → decisions → checks → review → evidence): should it be opt-in per stage? Each stage is off / observe / suggest / enforce (enforce applies only to work created after it's turned on); versioned presets minimal / standard / full (e.g. standard@1); stage contracts so your own tool can replace a stage; the team's choice lives in .loome/config/project.json delivery.pipeline (only the project may set enforce, personal config can only tighten); a stage that is off stays silent; no config = minimal. Also proposed: no personal exception to 'only tighten', and a single check may have its own mode (probation for noisy checks)."

> Yes (Recommended)

Asked: "Feedback issues: I read your earlier answer as 'issues go by default to the GitLab/GitHub project the harness was cloned from, but each issue is a draft a person confirms before it's sent' (the 2026-11-27 rule that data leaves the machine only after a person confirms still applies). Is that right?"

> Yes, confirm first (Recommended)

## 2026-11-30 (automatic feedback chain: the user's answers)

Labels: type=product, scope=loome

The user's answers to the first round of the automatic chain design (signals → intake → decisions → checks → code → review → evidence → regression watch). The research, the flow chart and the mechanism comparison are kept in the workspace's `local/research/auto-feedback-pipeline/` (R1 to R4). The backbone principle itself is not decided yet: the user agrees in general but is unsure about its extensibility. 〔Answered by "automatic feedback chain: opt-in per stage" above.〕

- **The hard check before merge runs locally.** It goes into a business repo's CI only when the user allows it, or when the repo already has one.
- **The reconcile work needs a trigger, not a new runner.** The trigger is a scheduled job (on the machine, or in a host such as Claude Code) or a person's input (the bot, or the user running an agent and calling it). The agent asks the user which trigger to set up and gives the commands. Once a trigger is set, the work is done by a skill, as the workflow does today.
- **Hosts: Claude Code, Codex and Antigravity** (enabled on the user's machine).
- **Transcript collection** (the agent's proposal, to which the user answered "yes"): only the user's own sessions on their own machine, stored as fingerprints, raw text never leaves the machine, off by default on colleagues' machines.
- **Feedback is reported by default as issues on the GitLab or GitHub project the harness is cloned from**, with the information the user adds in skills. 〔Agent's reading, to be confirmed: this sets the default destination; the 2026-11-27 rule that a draft is confirmed by a person before data leaves the machine still applies.〕 〔Confirmed in "automatic feedback chain: opt-in per stage" above.〕

### 用户原话

On the hard check before merge:

> Hard check before merge: should do it locally, unless user allow to add it into business repo, or there is already one in the business repo

On where the reconcile job runs:

> I think you mean we need a trigger, either a cronjob (on machine or the harness like claude code) or a user input (eg bot or user run claude and call it manually), we may let the agent ask user how to do it, but provide commands. if the trigger's set, what we need is a skill to do it, I don't think there are big different from what we are doing now

On which hosts to support beyond Claude Code and Codex:

> include antigravity, which is enabled on my computer

On transcript collection, asked as "Transcript collection: only your own sessions on your own machine, stored as fingerprints, raw text never leaves the machine, off by default on colleagues' machines.":

> yes, and the feedbacks will be reported to the gitlab or github (aka where's the harness cloned) issues by default, with info I added in skills

On the layered backbone principle:

> generally agree, but I'm hesitate on its extensibility

