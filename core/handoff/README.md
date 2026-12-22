# Handoff (`core/handoff/`)

Channel-agnostic Human-in-the-Loop (HITL) routing and human-gated outbound
handoff drafts for loome.

## What Lives Here

- `routing.py`: Structural HITL router (`resolve_hitl_route`) across six
  escalation types (`clarification`, `triage_decision`, `code_review`,
  `permission_admin`, `outbound_confirm`, `acceptance_release`), local identity
  alias resolution (`<state-root>/identities.json`), fallback chains, quiet
  hours, and anti-fatigue cooldowns.
- `drafts.py`: Human-gated outbound draft store (`<state-root>/handoff/`)
  enforcing four invariants:
  - **G1**: Trust-zone secret and internal-identifier scan before creation and send.
  - **G2**: Explicit target allowlist check (`delivery.handoff.allowed_targets`
    or `allow_origin_targets`; when `allow_origin_targets` is true, verified
    stored internal `issue` origins pass G2 unless `allowed_targets.adapters`
    is explicitly empty, the adapter is listed in `denied_adapters`, or
    `trust_zone` is `public_oss`).
  - **G3**: Draft review with SHA-256 verification and explicit `--confirm`
    before any external send; rejected drafts enter a 30-day suppression window.
  - **G4**: Idempotent send receipt (`sent.jsonl`) that prevents duplicate
    delivery and produces `reporter_notified` gate evidence.
- `hitl.py`: HITL items for the autopilot loop (design: `docs/design/autopilot-and-hitl-loop.md` section 8).
  - **Store**: `<state-root>/hitl/items.jsonl` (private, append-only events folded into items;
    `open_item`, `get`, `list_items`, `close_item`, `answers_for_run`, `mark_consumed`, `due_defaults`).
  - **Outlets**: the name in `<state-root>/config/autopilot.json` `outlets` (default `["local"]`) is the
    adapter directory; core loads `adapters/<name>/handoff/outlet.py`, else `adapters/<name>/notify/outlet.py`,
    by path. Contract: `send(item, ctx) -> receipt`, `target(item, ctx)` (required, fail closed; G2 checks it)
    and, for chat replies, `reply(origin, text, ctx)` with `reply_target(origin, ctx)`. `ctx` holds `owner_dm`
    and `settings`, the outlet's own entry of `autopilot.json` `outlet_settings` (keyed by outlet name).
    An item may carry `quick_replies` (`[{"label", "text"}]`, at most 12): a chat outlet may offer each as a
    one-tap reply that sends `text` to the chat as the owner; other outlets ignore them.
    G1 and G2 always apply, G4 keeps one receipt per (item, outlet) and per (item, "reply"), and G3 is
    skipped only when the declared target is the owner alone (owner device, or a DM to the routing owner).
  - **Delivery**: `notify` runs `notify_policy` (a configured argv command: item JSON on stdin,
    `send|hold|drop` on stdout; absent or failing means `send`), sends blocking items at once and
    queues normal ones for `flush`. Held and dropped items are never re-sent.
  - **Answers**: `answer` closes the item and dispatches by `origin.kind`: `run` drops a wake file in
    `<state-root>/autopilot/wake/` (the tick resumes the run from `answers_for_run`); `chat_thread`
    calls the origin outlet's `reply`; `record` (origin `{"kind":"record","record_kind","ref","basis"}`)
    only closes the item and returns `dispatch` `{kind, record_kind, ref, basis, answer, text, meta}`
    for the record's owning CLI to apply (`answer` takes optional `meta`, stored as `answer_meta`).
  - CLI: `delivery.py hitl list [--all]` (read-only), `hitl flush` (send the queued items; queued items now go out only on a tick or `hitl flush`, no longer on `hitl list`), `hitl show <id>`, `hitl answer <id> <choice> [--text ..] --by <who>`.

## Boundary

`core/handoff/` names no specific messaging tool, git host, or work tracker.
External delivery is delegated dynamically to `adapters/<adapter>/handoff/sender.py`
(drafts) and to outlet modules (HITL items).
