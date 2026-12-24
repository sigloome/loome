---
name: reviewing-decisions
description: Use when the SessionStart hook flags pending captured user turns, or when the user asks to review captured decisions, collect missed decisions, check for agent deferrals or missing 用户原话, or label recorded decisions.
metadata:
  loome-kind: loome
---

# Reviewing captured decisions

Batched review of raw user turns captured in `<state-root>/capture/ledger.jsonl` and audit findings on loome's decision records (project `loome`, see `docs/decisions.md`). Nothing is recorded until the user confirms the single batched digest.

## Procedure

1. **Fetch the review bundle** (never reads transcripts by hand when the ledger has the pair):
   ```bash
   python3 <loome>/install/loome.py decisions review
   ```
   The audit (`doc_audit`) reads the store's `project=loome` decision records.
2. **Stage 1 — Pair & classify** every turn in `pending_pairs` using `prev_assistant` (and `next_assistant` / `questions` when present) together with the exact `user_text`:
   - `decision`: user commits to a product, technical or process choice, approves a recommendation, or sets a constraint/policy.
   - `tentative`: exploratory or deferred to later research/discussion.
   - `preference_rule`: standing instruction or working preference for how agents behave.
   - `task_instruction`: one-off operational command.
   - `question`: information request with no commitment.
   - `none`: acknowledgement, status update, or unanswered prompt wrapper.
   - Multi-intent turns emit one row per distinct decision or preference, all referencing the same `ledger_id`.
3. **Stage 2 — Label & dedupe** every `decision` item:
   - Assign `type` (`product` | `technical` | `process` — for mixed decisions, the primary type of what the user's words decide), `scope` (`loome` | `project` | `person`), `repos` (affected business repos by registry name), and optional `decision_origin` (`user_override` when the user replaced an AI recommendation, `user_authored` for user-initiated choices, `ai_recommended` when the user accepted an AI default).
   - Check `dedupe` hints plus existing store records (`delivery.py data q --kind decision --text …`, loome's own with `--project loome`). Never dismiss a short reply (`needs_context_review`) without matching the paired question.
   - Combine with `doc_audit.deferrals` (every agent-decided `loome` record, to inspect for unapproved agent deferrals or unconfirmed choices) and `doc_audit.missing_verbatim` (non-agent records without `user_words`; a record is in one list only).
4. **Stage 3 — Present ONE batched digest** in this exact order and wait for one confirmation reply (e.g. "all", "all except 3; 5 is a preference"):
   1. **Conflicts & agent deferrals** (record disagrees with user words, or agent deferred a user decision without approval)
   2. **New decisions** (not yet recorded)
   3. **Recorded missing user's words (`用户原话`)**
   4. **Preferences / standing rules** (separate list; proposed as rules, never applied automatically)

   Each numbered row shows: `#`, `ledger_id`, verbatim quote, paired question/context, proposed `type` / `scope` / `repos`, and action.
5. **Stage 4 — Record confirmed items deterministically** (only after user confirms):
   - For every confirmed decision, run `decisions record` with `--ledger-id <id>` so the script copies the verbatim quote straight from `ledger.jsonl` without paraphrasing:
     ```bash
     python3 <loome>/install/loome.py decisions record --ledger-id <id> --type <t> --scope <s> --title "…" --decision "…" [--origin user_override|user_authored|ai_recommended] [--project <slug>] [--repo <name>]
     ```
   - `--scope loome` records become store records of project `loome` automatically.
   - For missing verbatim on an existing record, pass `--append-verbatim <ref>`.
   - Advance the cursor for already-recorded, non-decision, or user-skipped turns:
     ```bash
     python3 <loome>/install/loome.py decisions mark-reviewed <id> [<id> …] --outcome already_recorded|non_decision|skipped
     ```

## Rubric

When: R review (before presenting digest), W write (recording after confirmation).

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| DC-1 | Every user turn in `pending_pairs` was evaluated paired with its `prev_assistant` (and `next_assistant`/`questions` if present), never in isolation. | R | Must-fix |
| DC-2 | Short/generic replies (`dedupe.status == "needs_context_review"`) were never auto-dismissed by substring match alone; each was checked against the paired question. | R | Must-fix |
| DC-3 | The digest is presented in ONE message ordered strictly: (1) conflicts & agent deferrals, (2) new decisions, (3) missing `用户原话`, (4) preferences/rules separately. | R | Must-fix |
| DC-4 | Every proposed decision carries valid `type` (`product`/`technical`/`process`), `scope` (`loome`/`project`/`person`), and `repos` (registry names or empty). | R | Must-fix |
| DC-5 | Nothing is written to the store before the user confirms the digest (only `mark-reviewed` for unambiguously already-recorded or non-decision turns if appropriate). | R, W | Must-fix |
| DC-6 | Every recorded decision's verbatim quote was copied by `loome.py decisions record --ledger-id <id>`, never hand-typed or paraphrased by the model. | W | Must-fix |
| DC-7 | Preferences/rules were never applied automatically to rules files without explicit user approval. | W | Must-fix |

## Outputs and cleanup

- `<state-root>/capture/ledger.jsonl` — private machine-local raw prompt/reply ledger (mode `0600`, user data, never exported or synced; entries older than 90 days are pruned automatically by `decisions prune` / `decisions review`).
- `<state-root>/capture/cursor.json` and `metrics.json` — machine-local review cursor and capture precision/rate counters (regenerable / user state, never exported).
- Cleanup: `python3 <loome>/install/loome.py decisions prune --days 90` removes expired entries; removing `<state-root>/capture/` deletes only the local capture ledger and never touches recorded decisions.
