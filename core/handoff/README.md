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
    or `allow_origin_targets`).
  - **G3**: Draft review with SHA-256 verification and explicit `--confirm`
    before any external send; rejected drafts enter a 30-day suppression window.
  - **G4**: Idempotent send receipt (`sent.jsonl`) that prevents duplicate
    delivery and produces `reporter_notified` gate evidence.

## Boundary

`core/handoff/` names no specific messaging tool, git host, or work tracker.
External delivery is delegated dynamically to `adapters/<adapter>/handoff/sender.py`.
