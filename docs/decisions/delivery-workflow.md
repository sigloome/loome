# Decisions: Delivery workflow, tests and bugs

Part of the [decision record](../decisions.md), which states how decisions are recorded and indexes every section. Newest first.

## 2026-12-02 (autopilot code placement under the core-skeleton standard)

Labels: type=technical, scope=loome

Applies "2026-12-02 (harness core is a skeleton; capabilities are plugins; the bot is loome plus bot plugins)" to [autopilot-and-hitl-loop.md](../design/autopilot-and-hitl-loop.md).

- **A new `adapters/macos/`** holds the macOS resource-signal reader, the launchd job template and the desktop notification; core names no platform. It is the first adapter per operating system rather than per host or tool.
- **The tick and the `hitl` commands live in `core/delivery-workflow/` for now.** They reference only `core/workflow` contracts and ports, so they move out unchanged when delivery-workflow leaves core.

### 用户原话

Chosen options (recommended) to the two questions:

> 新建 adapters/macos/ (Recommended)

> 先放 core/delivery-workflow/ (Recommended)

## 2026-12-02 (after failed EQ retries, and a queue for non-blocking HITL items)

Labels: type=process, scope=loome

Extends "2026-12-02 (denied permission requests: EQ / SKIP / GATE)" and "2026-12-02 (HITL outlets and progress view: phase-1 boundaries)".

- **After 2 failed EQ retries:** if the step blocks the work that follows, treat it as GATE at once; otherwise skip it for now and report it as GATE at the end (a HITL item). Never a silent SKIP: a step only reaches this point because it was needed.
- **Non-blocking HITL items** go into a queue and are handled and sent together; there is no fixed batch-window default.

### 用户原话

> 如果这个是阻塞型的步骤，则当 gate，否则先跳过，最后当 gate 通知。我理解这一定是必须的步骤才会有变更 gate 的可能，那么则不能静默 skip

> 可以先实现一个队列，然后一同处理

## 2026-12-02 (denied permission requests: EQ / SKIP / GATE)

Labels: type=process, scope=loome

Design: [docs/design/autopilot-and-hitl-loop.md](../design/autopilot-and-hitl-loop.md) §6.

- **Three classes**, judged by structural fields (tool, command prefix, path class, network host, denial source), never by copy:
  - **EQ**: the effect is T0–T1 and inside what the run may do; only the spelling was denied → retry with an equivalent approval-free spelling, at most 2 retries per effect.
  - **SKIP**: T0–T1 but not required, or no equivalent spelling → skip it and state the impact in the final report.
  - **GATE**: above the run's ceiling (T2 and up), or credentials, permission changes, network outside the allowlist, OS grants; a user's "deny" is always GATE → no retry and never the same effect on the same target through any other tool, command, script or session. Unattended: write a HITL item, default "do not". Attended: ask in chat.
- **Rules.** HITL-6 is narrowed to EQ and SKIP; a new HITL-7 covers GATE. Both apply to attended sessions too.
- **Phase 2:** HITL-8, the runner remembers denied effects and a hook blocks repeats.

Resolves the reading of "可以跳过" left open in "2026-12-02 (autopilot scheduler and HITL loop: phase-1 boundaries)". Revises [principles.md](../principles.md) "a rejected permission prompt is not a request to stop" and "2026-12-01 (default-continue autonomy: stop only at hard HITL gates)": it holds for EQ and SKIP only, in attended and unattended sessions.

### 用户原话

> 按推荐定

## 2026-12-02 (HITL outlets and progress view: phase-1 boundaries)

Labels: type=product, scope=loome

Design: [docs/design/autopilot-and-hitl-loop.md](../design/autopilot-and-hitl-loop.md) §8–§9.

- **No presence or idle detection in the harness.** Only an extension point a user can plug in; no idle threshold.
- **Chat outlet uses interactive cards with answer buttons**, in phase 1.
- **No re-reminders** for blocking items for now.
- **Outlet content** follows the bot's existing rules for normal messages; no exception.
- **Background runs appear in the host's background-agent list** (Claude Code: prefer `claude --bg` with `--resume` once checks confirm it works with `--permission-mode dontAsk`, `--settings` and `--session-id`; `-p` until then).
- **No backup phone outlet.** Asked after a recommendation (a content-less reminder through a self-hostable push service, off by default), the owner declined it.

### 用户原话

> harness 不要做这么细致的外部检测，当然可以开放接口，供其他用户需要时接入；改成卡片；去掉；先不做再提醒；先按照普通 bot 来；可以让它出现；直接做；有推荐吗

On the backup phone outlet, after the recommendation:

> 那还是不要了

## 2026-12-02 (owner-only notices skip the G3 confirmation)

Labels: type=product, scope=loome

Revises "2026-12-01 (intake callbacks, HITL routing, and tiered input manageability)" (D-Q4) and [sedimentation-and-handoff-layer.md](../design/sedimentation-and-handoff-layer.md) §6.3 G3 ("never auto-sent") for one case: a notice whose only recipient is the owner (HITL reminders, digests about the owner's own items) is sent without the per-message `--confirm` and SHA-256 lock. G1 redaction, G2 allowlist and G4 idempotency still apply. Anything sent to another person or a group still needs G3.

### 用户原话

> 自己的话就不用确认了

## 2026-12-02 (autopilot scheduler and HITL loop: phase-1 boundaries)

Labels: type=technical, scope=loome

Design: [docs/design/autopilot-and-hitl-loop.md](../design/autopilot-and-hitl-loop.md).

- **Thin by default.** The design stays thin: few components, simple rules; heavier mechanisms only as later, optional steps.
- **Resources.** When memory pressure is high, pause starting new runs; detect runs that stopped unexpectedly (crash, reboot, kill) and continue them. No killing ladder. No token budget for now, but runs stopped by a quota window resume automatically once it resets; the model is chosen by configurable rules. No time-of-day rules; priority only orders the queue.
- **One loome per machine.** A machine has one global loome; the scheduler and the bot share its state root and one limits config.
- **Trigger.** Not tied to a timer: event wake-ups plus a slow safety tick are allowed.
- **HITL is its own loop.** Intake is the workflow loop; HITL (looking at intake, approvals, answering questions) is a separate loop whose touchpoints sit across the workflow's nodes. HITL items do not go into the intake queue.
- **Hard gates.** An unattended run stops at a HITL hard gate and turns it into a HITL item. Auto-pass rules may be added, but gates that truly need a person are not bypassed. Unattended runs end at "branch ready, awaiting acceptance"; no auto-merge. Each writer uses its own worktree, never the main checkout.
- **Questions.** Every question to a person carries an id, a deadline and a default; a reversible action continues with the default on timeout. Blocking questions are pushed at once; the rest are batched at breakpoints. DingTalk is one outlet among others.
- **Two classes of gates.** (a) Host permission requests during a run: the ones we do not need are skipped (denied; the branch stops; no route around). (b) Harness gates (HITL gates): each gate is configurable as auto-passable or not.
- **Intake rules** still only accept; other intake decisions are proposed and confirmed by a person in batches.
- **Danger tiers.** T0–T7 (read-only, reversible local, reversible shared, outbound send, irreversible data, production, credentials, money); default unattended ceiling T1, judged by item fields, pre-run plan, run-time permission profile and post-run diff, strictest wins. `personal-main sync` is an explicit exception allowed unattended and logged separately.
- **Permission boundary.** The sandbox is the primary boundary for unattended runs; allowlists cover only what the sandbox does not (non-Bash tools, unsandboxed commands). The scheduler passes `--permission-mode dontAsk` explicitly.
- **Resume.** Interrupted runs may resume automatically; steps with side effects continue from the step that failed, not from the start.
- **Flow sketch accepted.** Chat messages do not enter intake unless they are real work; touchpoints H1–H6 and their timeout defaults stand; a finished run is reviewed automatically before human acceptance; resume and timeout handling are separate checks inside one tick.
- **Code and leases.** The workspace-local implementation is being retired: scheduler code lives in loome; the lease tool keeps only the loome implementation and the deprecated copy is disabled. A second machine is out of scope.
- **Hosts.** Every agent-related part is checked for compatibility across hosts; where the desktop app cannot be driven from outside, use the CLI.

Revises:
- "2026-12-01 (intake callbacks, HITL routing, and tiered input manageability)" D-Q5: quiet hours are not used for now.
- [principles.md](../principles.md) ("a rejected permission prompt is not a request to stop") and "2026-12-01 (default-continue autonomy: stop only at hard HITL gates)": superseded by "2026-12-02 (denied permission requests: EQ / SKIP / GATE)", which settles the reading of "可以跳过" and applies to attended and unattended sessions alike.
- The bot's earlier practice of not resuming interrupted runs: narrowed to "resume, continue from the failed step".

### 用户原话

D-7d5cc37a:
> 我认为可以不要把内存管理做的太复杂，在内存压力较高的时候暂停启动任务，且有机制检测并继续意外停止的任务即可；暂时不做 token 的管控；token 先不设置上限，但是要有额度refresh 后自动继续的能力，模型可以有规则配置；不设置时间区别，优先级目前只作为前后顺序；在同一个 loome 中运行的共享一套限制配置；不一定是定时器；我还是希望我们的方案能够在一定程度上薄一些，避免过重过死的逻辑

D-fc156127:
> 没问题；我觉得没有问题；可以；强依赖 hitl 的确实没有好的处理方式，最多添加一些自动通过的规则；钉钉是一种出口，可能也需要别的；调研设计一下，危险内容肯定不能全自动

D-53d03ffa:
> 当前 workspace 应该会废弃，全用 loome 取代；最终只用 loome 的，帮我看看要怎么合并；不考虑

D-4d7eef74:
> 默认一台机器全局一个 loome，设计也往上面靠；没问题；哪里的配置？暂时不需要这个；intake 更多是 workflow 的 loop，hitl 应该有单独的 loop，hitl 可能是查看 intake、审批、回复问题等穿插在workflow 的各个节点；都合到 loome，且禁用废弃的；harness 所有和 agent 相关的部分都要调研兼容性；注意确认一下，桌面 app 不方便的话，改成 cli 也行

D-122704e6:
> 分两类，一种是 agent 执行时卡控的 permission requests，这些有些是我们不需要的，可以跳过，对应你说的那种情况；另外一个是我们自己 harness 配置的门控，这些需要能够自定义配置能否跳过；先这样；按建议；先这样；先这样；是；没问题；是；可以

## 2026-12-01 (intake callbacks, HITL routing, and tiered input manageability)

Labels: type=product, scope=loome

Extends [docs/design/sedimentation-and-handoff-layer.md](../design/sedimentation-and-handoff-layer.md) (D1–D11) and `IN-e7bed4ee` with six confirmed choices:

- **Tiered full-input traceability (D-Q1):** All channel/bot/manual inputs append to a private machine-local Tier-1 ledger (`<state-root>/inputs/<yyyy-mm>.jsonl`, mode `0600`, 90d TTL, never Git-synced); actionable items promote into `intake` and duplicates attach N:1 as `reports[]` preserving every reporter's `channel_origin`.
- **Intake buckets and telemetry hygiene (D-Q2):** `intake` gains `bucket` (`work` default | `telemetry`); `intake list` defaults to `work` (views: `triage|ready|waiting|snoozed|telemetry|archived`); `signals` applies kind-aware thresholds and clean repo extraction.
- **Auto-archive vs human-proposed stale close (D-Q3):** `reconcile` auto-archives `telemetry` items idle > 30 days into `archived` while preserving fingerprint regression reopen; `work` items never auto-close and only surface as `stale_work_candidates` for human batch confirmation.
- **Channel-agnostic callbacks and strict outbound gate (D-Q4):** `intake` declares `callbacks[]` and `channel_origin` (private, never copied onto shared `iteration`); `intake` and `gate advance` emit idempotent Outbox entries, run internal loome loops (`unblock_dependents`, `fixed_in`, closeout hints) automatically, and route all external/group notifications through `core/handoff/` (`HandoffDraft` G1–G4: trust-zone redaction, allowlist, SHA-256 + explicit `--confirm`, idempotent `sent.jsonl` receipt satisfying `reporter_notified`).
- **HITL routing and identity binding (D-Q5):** `core/handoff/routing.py` resolves 6 structural `HITLType`s (`clarification`, `triage_decision`, `code_review`, `permission_admin`, `outbound_confirm`, `acceptance_release`) from project role/repo metadata + private local `identities.json` aliases, with fallback chains, quiet hours, cooldown, and strict trust-zone isolation; `bot-harness` captures structured `channel_origin` and logs authorized inputs to Tier-1.
- **Sequencing (D-Q6):** Build core capabilities in a `loome` worktree first, then wire `bot-harness` and project configs in a workspace worktree.

### 用户原话

Original request (`IN-e7bed4ee`):
> intake 处理后可能需要有一些对应的回调，比如在相关位置通知相关人，或者调用 loome 的一些 loop 能力等，以及遇到需要 hitl 的情况去什么地方找谁；另外最好用户的输入都用 intake 记录，便于追溯。但是 intake 太多又会难以管理，可以调研一下怎么设计

Confirming D-Q1–D-Q6 recommended options:
> 继续

## 2026-12-01 (chain-level test coverage, benchmark-gated rubric rollout, and workspace test config)

Labels: type=process, scope=loome

Extends "2026-11-28 (tests as the definition of done: the user's answers)" and "2026-11-30 (shared engineering core: the user's answers)" (Q3).

- **Full rollout:** land the test-selection engine (`SEL-1`..`SEL-12`) in `testing.py`, land the chain-coverage & authoring-completeness rubric (`TA` + chain/mock discipline) across `development-workflow` and `reviewing-changes`, reinstall `~/.loome`, and configure `delivery.tests` for `loome-workspace` business repos.
- **Benchmark-gated for uncertain choices:** apply "2026-12-01 (benchmark-gated harness design for uncertain research-derived pipelines)" to ambiguous design trade-offs (e.g., `SEL` unmapped/smoke edge semantics and rubric split/wording) before finalizing.
- **Keep lightweight `gates.py`:** retain the 2026-11-28 Superpowers-style flow graph + independent review Must-fix rubric enforcement; hard mechanical blocking stays opt-in via `merge_check: enforce`.
- **Notify running sessions:** send a prompt notice to active peer sessions immediately so in-flight work maintains chain-level and regression tests.

### 用户原话

> A1: 完整落地，并且选型模糊的部分需要先用 benmark 验证再落地，并且先通知其他当前运行的 session 需要有对应的用例等维护（先用 prompt 发送就行）
> A2: (Recommended) 保持 11-28 决策：用流程图 + 独立评审 Must-fix rubric 约束，gates.py 维持轻量（后续需要强阻断时走 merge_check: enforce）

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

## 2026-11-30 (unified intake: absorb to-dos, direct chore completion, lineage and dependencies)

Labels: type=process, scope=loome

Supersedes the separate `tracking-deferred-work` (`todo.md`) skill recorded in [rules-skills-and-hooks.md](rules-skills-and-hooks.md#2026-11-28-porting-the-workspace-rules-and-core-skills-decided-by-the-agent).

- **One queue (`intake`), no separate `todo.md`.** To-dos, postponed work and follow-ups share concepts with `intake` and split mental models for both users and agents. `tracking-deferred-work` is retired (kept in `init.py`'s retired-skill set so old-workspace migrations still drop it) and `triaging-intake` owns all deferred work.
- **Automatic pickup uses `intake`'s existing `accepted` + `auto_start` + `priority` model.** `P0`/`P1` with `auto_start: true` start immediately (`mode: immediate`); `P2`/`P3` with `auto_start: true` wait to be pulled automatically when an agent is free (`mode: when_idle`). Items with `auto_start: false`, an open non-date `trigger`, an unresolved `depends_on` target, or a bug without `repro` are excluded from `intake list --ready` and `intake next`.
- **Small accepted non-bug chores complete directly as `done`.** `intake complete <id> --by <who> --result "…"` finishes a small chore without creating an iteration or working folder. Bugs still follow the bug workflow (`start` → iteration).
- **Explicit relationships, always originating from `intake`.** `intake --derived_from--> intake | iteration | task | decision` tracks lineage (splits, leftovers, follow-ups) without blocking; `intake --depends_on--> intake | iteration | task` gates readiness (`released`/`done` for iterations/tasks; `done`, or `linked` with all iterations `released`/`done`, for intakes; cycles rejected). Keeping `intake` as `src` ensures private link events stay out of shared project exports.

### 用户原话

> should the todos be included into intakes as automatical intake, which run when the agents are free. and maybe we should manage the relationship between intakes and intake to requirement ( intake may be derived from another intake or requirement)

> what I want are:
> - todo and intake share some concepts, this will confuse agents and users
> - I want todo to be done automatically, can intake already have this concept

On the choice between uniform iteration lifecycle vs completing small chores directly as `done` ("should intake allow completing small chores directly as done without creating an iteration?"):

> use this
> and do it then apply it in the current loome ws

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

## 2026-11-30 (autonomous switchable technical choices during PM prototyping)

Labels: type=process, scope=loome

Extends the PM prototype flow (`core/delivery-workflow/docs/prototype-flow.md` and `profiles/product-manager/README.md`) per the user's request below.

- **No technical decisions surfaced during PM prototyping.** When the agent meets a meaningful technical-only problem (one with no product impact), it does not ask the PM to decide it.
- **Survey, pick a switchable provisional solution, and record candidates.** The agent automatically surveys candidates, picks one provisional solution (`chosen`) that keeps the technical boundary easy to switch, and records a `decision` with `type: technical`, `stage: prototype`, `status: proposed`, `chosen`, and `candidates` (each naming an alternative and its comparison / switchability).
- **Enforcement and tests.**
  - `core/store/model.py` validates `chosen` and `candidates` (`name` + `comparison`/`summary`) on decisions.
  - `delivery.py gate advance … --phase selected` refuses a `stage: prototype` technical decision prematurely marked `decided`, and refuses one with `chosen` that lacks at least two compared `candidates` (or `skip_reason`).
  - `delivery.py gate advance … --phase planned` accepts a `stage: prototype` technical decision as settled when engineering promotes it via a `decided` `stage: dev` decision (`promotes`) or switches to another candidate (`supersedes`/`revises`).
  - Rubric rules `PM-10` and `PF-06` and unit/workflow tests in `test_data_store.py`, `test_delivery.py`, and `test_profiles.py` verify the workflow and harness behavior.

### 用户原话

> I want to add a thing that, when it's in the pm prototype flow and the agents meet a technical only problem ( which means it does no matter to product problems) and which does matter, then automatically survey and decide one solution but still open for the other candidates, which makes the switch of technical design easily. then add it into the decision and also remark that what are the other candidates and their comparisons. this also should have related tests for the workflow & harness (no technical decision coming up during pm prototyping)

## 2026-11-30 (product prototypes in core: decision labels, ports, a PM profile: decided by the agent)

Labels: type=technical, scope=loome

Builds what the user approved for loome core in the PM demo work (workspace `local/research/pm-demo/index.md`, Q11, Q13, Q23, Q26; the labels themselves are "decision labels and the capture loop" in principles-and-process.md). The agent decided the details below; none is framework-wide beyond what the user approved, and the user can overturn any of them.

- **Decision labels in the store.** `type` (`product`, `technical`, `process`) and `scope` (`loome`, `project`, `person`) are optional data keys of a decision, validated on write; `repos` was already a list. Records without labels stay valid; `q --type <type>` filters decisions, `q --type none` lists the unlabelled ones (for the labelling batch). The label is `scope`, one value, beside the existing `scopes` list of `<repo>:<path glob>`; the names stay as the user's decision gave them. 〔Agent's reading of "technical decisions provisional": `proposed` is the provisional state; no new status.〕
- **Prototype phase and handoff gate.** A `prototype` phase (work-item status `draft`) comes before `selected`, only for work that starts as a prototype. Advancing to `selected` from it needs `handoff` evidence (`proto/<name>` branch, acceptance-case count, zero open product decisions), and `gate advance` also checks the store: refused while the iteration has no `acceptance` list or a linked product decision is `proposed`. For an iteration that came through that handoff, entering `planned` is refused while a linked technical decision is `proposed`; other iterations are unaffected.
- **Flow doc** `core/delivery-workflow/docs/prototype-flow.md`: prototype on `proto/<name>`, never merged into engineering branches; the engineer starts a normal feature branch from the repo's usual base; decided product decisions and acceptance cases bind, technical decisions are provisional; then the normal lifecycle and release.
- **Ports and leases in core, inside `delivery-workflow`.** Classification check: no existing category holds dev-server runtime tools except the delivery workflow, which already owns the project's delivery config and CLI; a new top-level group would duplicate it. So: `delivery.ports.services` in the project config, `delivery.py ports list|preflight|run` and `delivery.py lease …` (`ports.py`, `leases.py`). Every port belongs to one service (a port listed twice is a config error), fixed ports are singleton services with a lease (`port-<service>`) that `ports run` requires the caller to hold, `ports run` makes the preflight part of starting, and a port the process may not probe (a sandbox) counts as unknown, never free. The lease logic is the project's `lease.py` with its file format unchanged, so both can share one lease directory during migration. The slot runner and the commit guard stay project tools.
- **Role profiles.** Classification check: `profiles/` already means "base + a stricter specialization"; a role fits that, so it holds role profiles too rather than a new category. The first is `profiles/product-manager/` (rules as a rubric, a skill list, an environment fragment with only `ask` rules and a posture no looser than the host defaults), applied through the person layer's `environments/colleague.json`. `core/environments/colleague.json` is unchanged and stays non-relaxed; a test checks both.

### 用户原话

Recorded in the workspace's `local/research/pm-demo/index.md`:

On the PM role (Q11):

> we should add it, and add a flow where we turn the pm demo to a real product to be released

On port clashes (Q13):

> loome should have a solution for conflict ports, if no, add it

On the loome core changes: decision labels, a port tool, a PM role (Q23):

> yes

On how prototype branches merge (Q26):

> prototype and engineer branch should be seperate

## 2026-11-30 (shared engineering core: the user's answers)

Labels: type=process, scope=loome

The user's answers to Q1–Q5 of the proposal [docs/design/shared-engineering-core.md](../design/shared-engineering-core.md), relayed verbatim to the automatic-chain session by the session that ran the questions. Benchmark side: see [benchmark-and-eval.md](benchmark-and-eval.md).

- **Q1: one shared core.** Business code and the harness share one verification loop (vocabulary, loop, selection, gate, run record) in `core/delivery-workflow/`, with a command runner and a bench runner as adapters.
- **Q2: one `review_gate` key** (`required` / `auto`, switchable off with `enabled: false`) replaces `human_acceptance_before_merge`, which is read as its alias. Defaults: business merge `required`; harness `required` for session-derived tasks and rule, skill or hook fixes; `auto` otherwise.
- **Q3: no random sample.** Which tests a change adds and which cases a run includes is decided by a rubric, not by a count. At minimum the tests cover the main usages, the complex logic and the vulnerable parts. The rubric is written from a survey of public practice (the workspace's `local/research/auto-feedback-pipeline/R6-test-selection-rubric.md`) as [docs/design/test-selection-rubric.md](../design/test-selection-rubric.md). 〔Agent's choice: its thresholds start as written and are tuned after a trial run.〕
- **Principle: skills and prompts in the harness are written as rubrics.** Recorded in `AGENTS.md` as a rule for writing loome's skills and prompts.
- **Q4: flakes as recommended.** Rerun failed cases once; a case that passes on rerun is marked flaky; a flaky result never counts as red or green evidence; quarantine only by a recorded decision, listed in every report.
- **Q5: the bench runner stays dev-only** in `dev/bench/`, with the core defining the port so it can move later.

### 用户原话

Q1: "yes"

Q2: "yes"

Q3:

> I don't think the number of tests is random, tests would cover main usages and the complex logics at least, and also vulnerable parts, survey and write in a rubric way (skills and prompts should be rubric in harness and skills, note it down)

Q4: "as you recommended"

Q5: "as you recommended"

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

## 2026-11-28 (decision lookup over-reports: decided by the agent)

Labels: type=technical, scope=loome

The main session relayed the A/B screen's finding 2 (decision lookup over-reports, `decision-lookup-02`; workspace `local/research/harness-skills-framework/ab-screen-20261128-report.md`). The agent decided the fix; the user can overturn it.

- **Cause.** In every arm B trial the agent grepped the Markdown archive, like arm A, and never used the store. Arm B's always-on rules said nothing about decision lookups, and the guidance in `iteration-record.md` was never reached. The extra decisions it reported were on the same topic, not replaced ones: background (a share counted as a parent's), neighbouring rules (transfer to purchase) and App scope. The import and the scope matching were not involved.
- **A store gap found on the way.** `q` dropped superseded records but returned revised ones unmarked. In the real archive, D-190 is revised by D-417 and D-440 by D-442, and a `--text 待分配` query returned D-190 as if it still held.
- **Fix.**
  - An always-on router line: report only the decisions still in force that the change must obey, each with its effect; follow supersede and revise chains; leave related or background decisions off.
  - The same guidance, in full, in `iteration-record.md`.
  - `q` results carry `revised_by` (and `superseded_by` with `--include-superseded`).
- **Not fixed.** A later decision that overrides an earlier one without naming it can't be linked by the importer. For example, D-370 sets aside "分享老师优先" (D-51, D-300). The agent has to read the reviser's text.

## 2026-11-28 (tests as the definition of done: decided by the agent)

Labels: type=technical, scope=loome

These follow the user's request and answers in the two sections below. None of them matched an ask case, so the agent decided them; the user can overturn any of them. The survey is in the workspace's `local/research/harness-agnostic-core/T-tests-definition-of-done.md`.

- **Where it lives.**
  - The flow is `core/delivery-workflow/docs/tests.md`. Its mermaid flow graph is also in the `development-workflow` skill, which the agent reads while working, as the user asked ("a graph to denote the flow").
  - The rubric is `core/delivery-workflow/docs/test-rubric.md`, checks TD-1 to TD-12. It is written as a review document, so the reviewer hands it to one independent review agent; the review trigger table and the dimensions index name it by path. It stays with the delivery workflow because the development flow applies the same checks.
  - The `development-workflow` and `following-development-process` skills, the bug workflow and `stages.md` point to it. Weakened, circular and zero-count tests stay in the review's TS-1 to TS-3 and are not repeated in the rubric.
- **Selection is file-level and runner-neutral.**
  - `delivery.py test select|run|record|status|policy` reads `delivery.tests.<logical repo>` from the project config: test-file globs, command templates (`{files}`, `{names}`), a count regex, `map` rules, `full_triggers`, `ignore` and the full-suite policy.
  - By item, it picks test files whose text names the item's or its tasks' aliases. By diff, it picks changed tests, tests that `map` rules derive from changed files, and tests of open items whose `scopes` cover the change. A change to a `full_triggers` file switches to the full suite, the fall-back of test impact analysis.
  - An empty selection is an error, never a pass, and files nothing covers are listed as `unmapped`.
  - Import-graph or coverage-based selection is left to the runners (Jest and Vitest `related`), because each needs runner-specific code.
- **Runner recipes are config, in `adapters/test-runners/README.md`.** That covers Maven with JUnit 5, Vitest, Jest, Playwright, `node --test`, pytest and unittest. It is one package for several tools because the recipes are a few lines each with no code; core names no runner.
- **Counting.** A run passes only with exit code 0 and at least one non-skipped test counted by the repo's `count` pattern. A run with no readable count is `no_tests`, which doesn't pass. This keeps the existing rule that zero tests don't count.
- **`testrun` records** (`tr-`, `TR-…`, shared) hold the selection, command, counts, outcome, `expect` (`fail` for a bug's red run), commit and dirty flag, output tail, log path, trigger, `by` and transcript reference. They link `verifies` to items. Full logs go to `<requirements workdir>/test-runs/`, not the store.
- **Acceptance criteria** are an item's `acceptance` list, numbered `AC1`… in order. Tests name them as `<alias>.AC<n>`.
- **No gate change** (the user's answer). `test status` reports the rubric's mechanical checks (`missing`, `done`, `red_then_green`), and the `tests` gate evidence lists run aliases in `runs`.
- **Full suite.** `full_suite` is `on_merge` (default), `manual`, `scheduled` (with `schedule`, run by the host's scheduler) or `never`. Failures already present in a recorded full run on the base commit are baseline and don't block. No nightly job is set up now, because the repos' CI mostly runs no tests.
- **Task platform.** No test-case writes are added. A project may later mirror acceptance-level cases and one result per release, after the user confirms each write.

## 2026-11-28 (tests as the definition of done: the user's answers)

Labels: type=process, scope=loome

The four framework-wide questions of the tests-as-done design, each asked with a recommendation.

- **A test names the work item it proves, in the test itself.** The test's name or tag carries the item's alias, e.g. `[T-1a2b3c4d]`, and loome finds an item's tests by scanning for it.
- **No mechanical gate on test runs; follow Superpowers' way.** The workflow is drawn as a flow graph in the skill and the agent follows it in natural language, as Superpowers' TDD skill does. 〔Agent's reading: the stage gate is not changed to require recorded runs; the rubric and the flow graph carry the rule, and the reviewer applies the rubric.〕 〔Narrowed only for projects that set `merge_check: enforce`: "2026-11-30 (automatic feedback chain: the open design questions)", Q2.〕
- **The full suite runs by a per-repo policy.** By default it runs when merging to main. A repo can set it to never, manual only, or scheduled, because a large repo's suite can be very long.
- **Test runs are a new shared kind in the data store** (`testrun`, alias `TR-…`), linked to the item they verify.

### 用户原话

On how a test is linked to its work item: "ID in test (Recommended)".

On whether the stage gate blocks without a recorded passing run:

> I think you may refer to what Superpowers does. I remember it just using a graph to denote the flow and a natural agent to follow the flow. I remember it works really well

On when the full suite runs:

> I think that depends especially on the amount of tests. When the repository gets large, some tests would be really a lot. So, by default, it runs when merging to main, but it can be configured as never, manually only, or scheduled

On where test-run records live: "New store kind (Recommended)".

## 2026-11-28 (tests as the definition of done for project work)

Labels: type=process, scope=loome

The user's direction. The design decisions follow in their own sections.

- **Tests are created and stored with the work.** Building a feature or fixing a bug creates or updates the project's tests (unit, E2E and so on), so they can check that every functionality has been met.
- **Passing tests are the definition of done.** When a feature's tests pass, the feature is ready; when a bug's tests pass, the bug is fixed.
- **Test cases are organized so a part can run alone.** Agents run only the tests for the feature at hand instead of the whole suite every time, since the suite may grow too large to run on every turn.
- **Survey how to write this into the workflow, and write it as a rubric.**
- 〔Agent's reading: "On your floor" is taken as "in your flow", meaning loome's development workflow. "run the four tests" is taken as "run the full tests", and "in each term" as "in each turn".〕

### 用户原话

> Oh, I remember something. On your floor, we should create and store tests (unit tests, E2E tests, etc.) for the project, so that we can check if all functionalities have been met. This should be done when we are building new features and fixing bugs.We shall get into a situation that the feature pass, the tests are passed means that our features is ready and the bugs is totally fixed.
>
> Moreover, we should organize the cases, so that we can run the part of the feature test only instead of run the four tests all the time, because the test, the tests may be a lot, maybe too many to run in each term.Yeah, that's very important, and a survey about how to write this in workflow and write it in a rubric way.

## 2026-11-28 (delivery workflow port: decided by the agent)

Labels: type=technical, scope=loome

Minimum-v1 item #1 for the A/B benchmark (workspace `project/research/harness-skills-framework/eval-loop.md` §11.5): the workspace's `modules/delivery-workflow/` (skills `triaging-intake`, `development-workflow`, `requirements-management`, its docs and the intake tool) ported into loome. None of these matched an ask case (pause, framework-wide, irreversible, conflict with the user's words, database), so the agent decided them by the recorded decisions. The user can overturn any of them.

- **Layout.**
  - The generic workflow lives in `core/delivery-workflow/`: conventions in `docs/`, the agent CLI `delivery.py` with its modules, and config examples.
  - The three skills live in `core/skills/` with `metadata.loome-kind: loome`.
  - Tool specifics go in adapters: `adapters/tapd/` (requirements provider, intake channel, timesheet) and `adapters/dingtalk/` (chat intake channel, document sync).
  - Project settings stay project config, in the project's `.loome/config/project.json`: workflow settings in a `delivery` object, docs and locations as `paths.intake_rules`, `paths.intake_guide`, `paths.requirements` (default `<state-root>/requirements`) and `paths.requirements_provider_rules`. This follows "porting the workspace rules and core skills". Workspace `project/delivery/` is the worked example; its values are not copied into loome.
- **Project data goes through the `loome data` contract** (`core/store/README.md` on `feat/data-store`).
  - Intake items are `intake` records (private). Accepting and starting one creates or links an `iteration` with a `led_to` link; the intake keeps `work_items`, the iteration keeps `sources`. One intake item can lead to several iterations.
  - Tasks are `task` records under their iteration. Decisions are `decision` records linked `applies_to` the iteration.
- **Intake follows the loome model, not the workspace's.**
  - States: new / needs_info / accepted / deferred / declined / duplicate / linked; `linked` replaces the workspace's `started`.
  - `needs_info` records who it waits on.
  - Marking a duplicate needs a reason, and it may point to an intake item or a work item.
  - A bug can't be accepted without a `repro`. When a rule matches a bug that has no `repro` yet, the match is kept and applied once the `repro` is recorded.
  - Everything else (dedup by source and ref, rules that only accept, edit with `--review`, sort order, time handling) behaves as in the workspace.
- **Stage gates keep the workspace's phases and evidence checks,** and add the bug evidence keys from "bug workflow decisions": `root_cause` and `fix_decision` for planned, `regression_test` from verified on, `reporter_notified` for completed.
  - Advancing a phase also sets the iteration's work-item status: selected → ready; prepared to implementing → in_progress; verified to merged → verifying; released → released; completed → done.
- **Other differences, all small:**
  - Intake `--project` (the logical repos an item touches) is `--repo`, stored as `repos`, because a record's `project` is the project slug. Rules keep the `project` condition name, so workspace rule files work unchanged.
  - The workspace wrote a source-record file into the requirement folder at start. loome keeps that on the iteration as `origin`, but only non-personal fields: the intake item, source channel, priority, due time, and who accepted and started it, when and why. The requester, their words, refs and links stay on the private intake item behind the `led_to` link, because iterations are shared and leave the machine on export.
  - Agents read and write records through `delivery.py data …`, which passes the `loome data` command line through to whichever store is installed. `delivery.py tasks <iteration>` lists an iteration's tasks.
  - `gate advance` checks that the evidence file's `requirement_id` belongs to the iteration, in place of the workspace ledger's scope and fingerprint check.
- **The commit-time gate** is the hook port's `core/hooks/commit_gate.py`. It finds `core/skills/development-workflow/scripts/check_gate.py`, a thin entry over `gates.check` with the workspace checker's interface. The hook reads evidence only from `<state-root>/requirements/`, which is the default of `paths.requirements`. A project that moves `paths.requirements` elsewhere loses the commit-time check until the hook reads the project config.
- **Left to other v1 items:** the chat-reading skill that the DingTalk intake channel uses belongs to the skill-port items, per "skill placement".
- **Not ported:** the workspace's binding-based run ledger (`workflow.py`, `records.py`, `install.py`). Its records map onto the data store, and it was never installed in the workspace (no binding), so arm A cannot use it either. Its pure helpers (allocation, sync intent, work summary, git snapshot, spec checks) are ported unchanged behind `delivery.py`.

## 2026-11-28 (bug workflow decisions)

Labels: type=process, scope=loome

The user accepted the four recommendations of the bug-workflow survey (workspace `local/research/harness-agnostic-core/W2-bug-feature-workflow.md`). This settles the open question in "bug fixing as a workflow: report, reproduce, fix" below.

1. **Bugs and features share one workflow.** Bugs use the same 7 work-item states and add evidence gates:
   - reproduction, required before intake accept;
   - root cause, candidate fixes, a small benchmark and the fix decision, required before work starts;
   - a regression test, required before release;
   - notifying the reporter, required before done.
2. **Reproduction is a hard gate for accepting a bug.** It happens in an environment set up from the report. A bug that can't be reproduced gets `needs_info`, then `declined` ("cannot reproduce"). Production incidents are first stopped outside the work-item flow; the bug item created afterwards passes every gate.
3. **Bugs in loome itself are reported as issues on the GitLab mirror,** where colleagues can reach them.
4. **A small benchmark of candidate fixes is the default.** It compares about two candidates on the repro test. It may be skipped only when one fix is obvious, and the reason must be written down.

### 用户原话

> Go as what you recommended

## 2026-11-28 (bug fixing as a workflow: report, reproduce, fix)

Labels: type=process, scope=loome

The user's direction; to be surveyed, nothing decided yet.

- **One common way to fix problems,** whether they come from the harness, a harness submodule or a project built with it, since the harness is used to build any software.
- **The proposed flow:**
  1. collect the problem automatically, including the environment, its configuration and how to reproduce it;
  2. check and reproduce it;
  3. survey for the cause and for ways to resolve it;
  4. test the candidate solutions, usually with a small benchmark;
  5. decide on a solution;
  6. apply it.
- **Problems may need reporting to someone else.** For example, a person using the harness reports to the user. A report is generated and sent to a proper channel (issues, TAPD, chat, etc.). The receiver takes it in as intake, fixes it in a running runtime environment, and releases it.
- **Open question:** should bugs have a separate workflow, or bug-specific nodes in the feature workflow? The user thinks the two flows are similar and should probably share one workflow, while bugs have some separate requirements (how to report and how to reproduce).
- **Rule and skill changes should probably go in sub-docs,** not in `AGENTS.md` itself. 〔Agent's reading of "a sub doc instead of agents MD itself".〕

### 用户原话

> What's the update config and should it all of them go to go into agents markdown I think it may be a sub doc instead of agents MD itself. Moreover,
> In the we are building, I think now should a common way that to fix the issues of the harness itself or a sub module of the of the harness or a project, we are using the harness to build basically anything of the software or engineering. So is that we should if we me we first we shall try to collect the problem automatically including the environment, the necessary environment configuration, the way to reproduce it, then we shall to check it first,
> Reproduce the situation and survey on it to find find the reason it occurs and find some ways to resolve it. Then test the solutions and generally a small benchmark and then decide a solution and then apply it.
> Also since something may since of example, we may not just resolve the issues ourselves, we may need to report it, For example, if something someone else is using the harness and he or she should report the situation to me, so he so a report should be generated and put report to a proper,
> 嗯，A proper way for example issues TAPD or charting ETC and then the receiver receive it as a intake and do it run do it in a running runtime environment, and then release it. So what I'm saying is that this is a common way to,
> For a workflow and to fix a bug. Yeah, so I'm wondering if we should have a separate workflow or some, some work, some nodes in the workflow to, for the bug,
> Bug fix problem only, which means the, the,
> How to report them and how to reproduce them, but I think its this,
> This flow is quite similar with quite similar to the way we, to the way we build a field,
> Build a feature so I thought it so maybe I think we should show this this bug and feature should sell workflow basically but they do have some separate requirements, yeah that's what I think and do you mean server survey on this topic and make some suggestions.
