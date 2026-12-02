# Decisions: Intake processing

Part of the [decision record](../decisions.md), which states how decisions are recorded and indexes every section. Newest first. Earlier intake decisions (queue, callbacks, buckets) are in [delivery-workflow.md](delivery-workflow.md).

## 2026-12-02 (intake processor: periodic HITL push to the owner)

Labels: type=product, scope=loome

From `IN-a3bdcc86` (derived from `IN-9f005066`); project records D-6f4453a4 and D-c8462f57. Builds on "2026-12-02 (autopilot scheduler and HITL loop: phase-1 boundaries)" and the HITL item store in [autopilot-and-hitl.md](autopilot-and-hitl.md).

- **When:** processed items waiting for a decision are pushed to the owner on a schedule; default 09:30 and 13:30, configurable. Nothing is sent when nothing waits for a decision.
- **Through main's HITL loop, not a second mechanism:** each item waiting for a decision is one `triage_decision` HITL item (choices = decisions, recommended = the processor's suggestion) in the HITL store, sent through the configured outlets; a changed suggestion supersedes its HITL item. Answers — a card button, a chat reply the bot recognises, or a session — all go through `hitl answer`, which dispatches a new generic `record` origin back to the intake item (`prep-apply`).
- **Every push shows the whole list:** each scheduled push also sends one overview of all items still waiting for a decision, whether or not they were shown before. This is the intake exception to "no re-reminders" in the HITL loop decisions.
- **Replies:** configurable; phase 1 supports both a session and the chat channel.

### 用户原话

> 另外还有一个，自动预处理、分类后的 intake 也需要定期进入 hitl，触达用户，让其决策

> 9:30和 13:30,这个要可配置

> 可配置，先两个都有

Asked whether to align the push with main's HITL queue (outlet cards, `hitl answer`) or keep a separate push:
> 对齐到 main 的 HITL 队列 (Recommended)

Asked whether unanswered items should be reminded again ("no re-reminders" in the HITL decisions vs a 3-day re-push):
> 每次都提示总的 intake，不区分是否提示过

## 2026-12-02 (intake processor: digest and preprocess owner-related intake before triage)

Labels: type=technical, scope=loome

From `IN-9f005066` (auto-preprocess) merged with `IN-3ce0e227` (auto-digest); project records D-ca8f1223 and D-fbb7ef17. Extends "2026-11-30 (unified intake …)" and stays within the workspace decision D-122704e6 (rules only accept; everything else is suggested by the system and confirmed by a person in batches; unattended runs capped at read-only / reversible-local).

- **Scope:** only owner-related open items: `requester` or `assignee` is the rules `owner`, or `source=manual` with no `requester` (old personal to-dos). States `new`, `needs_info` and `accepted` (not yet started); items with an open `trigger` or unresolved `depends_on` are skipped.
- **One processor, digest first:** a single pass digests (duplicate, attach-report, relates/derived_from/depends_on, group, kind, priority and decision suggestions), then preprocesses what is left; results are suggestions only and are applied only after the owner confirms the triage batch.
- **Bug depth:** phase 1 is read-only static investigation (code, logs, recent commits, decisions) with suggested repro steps; no failing tests, and `repro` is never written automatically.
- **Manual first:** phase 1 is a processing mode of the `triaging-intake` skill (reference `processing.md`) plus two deterministic CLI pieces: `intake list --view prep` (owner-related, `prep` missing or stale by content fingerprint) and `intake prep-record` (stores a structured `prep` field). No runner or scheduler; a later scheduler reuses the same skill. (Extended the same day by "intake processor: periodic HITL push to the owner", which adds the `delivery.intake_processor` config block, `push`, `--view decide` and `prep-apply`.)
- **Storage:** `prep` on the private intake item (summary, fingerprint, host, commits, digest); details only in the machine-local `<state-root>/research/intake/<ref>/prep.md`; never copied into project repos or iterations. `intake start` reports `prep_path`.

### 用户原话

Original request (`IN-9f005066`):
> 记一个 intake，调研一下怎么自动预处理并记录 intake 相关信息，比如 bug 先自动排查，feature 先自动调研，方便用户启动

Confirming the four research recommendations (scope, static-only bugs, merge with auto-digest, manual command first):
> 按你的建议

On merging with existing classification/aggregation:
> 另外现在是不是有 intake 分类/聚合的逻辑，可以放一起

Confirming the two open design points and starting implementation:
> 按建议，开始实现
