# Decisions: Autopilot scheduler and the HITL loop

Part of the [decision record](../decisions.md), which states how decisions are recorded and indexes every section. Newest first. Split out of [delivery-workflow.md](delivery-workflow.md) when that file reached the doc budget.

## 2026-12-02 (multi-subscription quota balancing across Claude Code, Codex and Antigravity)

Labels: type=technical, scope=loome, repos=none

Design: [docs/design/quota-balancing.md](../design/quota-balancing.md). Intake IN-3fbe9580, decision D-d0a11ac8. Extends the autopilot phase-1 design ("2026-12-02 (autopilot scheduler and HITL loop: phase-1 boundaries)"): `quota()` is pulled forward from phase 2 into this round, and Codex and Antigravity (`agy`) are scheduled now instead of later.

- **Two independent capabilities.** (1) Auto-continue: a run stopped by quota exhaustion resumes at the reset with the same session, host, model, account and config. (2) Task-level scheduling: a quota pool is chosen only when a task starts, never mid-task.
- **Windows.** The weekly window is primary; the 5-hour window is a hard cap, and 5-hour blocks are handled by auto-continue.
- **Host by task type.** Hosts are matched by task type first, structurally (explicit `--task-type`, or mapped from the intake `kind` or workflow stage); no keyword classification. Resume keeps host, model, account and config so prompt caches hit; a task never switches host mid-task.
- **Cross-host review** is a configurable capability. Like balancing, it is off by default (`cross_host_review: false`), so a new user's reviews stay on their primary subscription; the reviewing-changes skill picks the reviewer host with `quota pick` (RH-1).
- **Balancing unit** is a quota pool. Antigravity counts only its first-party (Gemini) group, read with `agy usage --json`.
- **Reserve.** The primary-entry subscription (Claude) keeps a reserve, default 5% of the weekly window.
- **Personal configuration.** The config is strongly personal: `delivery.scheduling` in `user/environments/<env>.json`, merged loome default < person < environment profile.
- **Scope of this round.** All capabilities for all three hosts ship this round, split into subtasks S1–S6.
- **Agent-chosen technical defaults (the user may change them).** Claude quota is read through a tiny CLI probe (`claude -p`, Haiku, reading the `rate_limit_event` windows), updated for free from the run events of every Claude run, with the transcript scan as fallback; the OAuth usage endpoint is opt-in only, through a user-configured command, and loome never reads the Keychain. Balancing is off by default (`balancing.enabled: false`; see the user decision below): without it a task goes to the primary pool; auto-continue is unaffected. Ranking metric: weekly pace surplus = (remaining_fraction − reserve) − (time_to_reset / 7 days). A missing reading gets a neutral pace score; a stale one (older than `stale_after_min`, default 30) still scores while its reset is in the future, since remaining only falls until then. A hard cap (5-hour window exhausted, weekly remaining at or below the reserve) still applies while its reset is in the future; a window whose reset has passed counts as refreshed. The reserve applies to the weekly window only.

### 用户原话

D-664d4a43 (2026-12-02, Claude quota via CLI and balancing off by default; revises D-d0a11ac8):
> can you get it from cli?
> and by default the load balance ability is off for new users

D-d0a11ac8:
> 以周为主，但是如果被 5 小时卡住的话，需要有自动继续的能力（自动继续和调度的能力可能要拆分成两个能力）；先以任务维度，注意 resume 等要用同样的配置，以提高 cache 命中率；可以做成一个可配置的能力；本次都要覆盖，但是可以拆分子任务；agy 只统计一方模型的额度；我一般都用 claude 作为主入口，所以对应的 subscription 需要留一点额度备用，默认 5%；另外这些配置是个人强相关的，所以要支持灵活配置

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

