# decisions

The batched decision-capture loop: collect raw user prompts and the preceding assistant message via cheap hooks, review pending turns on demand (prompted by a one-line `SessionStart` notice), confirm one batched digest, and record confirmed decisions with verbatim quotes copied straight from the ledger by ID.

Design: `docs/decisions.md`, "2026-11-30 (decision labels and the capture loop)"; loome's own decisions are store records of project `loome`. Python standard library only.

## Privacy and retention

- The capture ledger lives at `<state-root>/capture/ledger.jsonl` (file mode `0600`, directory mode `0700`), alongside `cursor.json` and `metrics.json`.
- It is **machine-local and private**: `loome sync` and `loome data export` never read or export it, and `loome doctor` flags `capture/` if tracked in the env repo or a repo install's `local/`.
- Entries older than **90 days** (`RETENTION_DAYS = 90`, override via `LOOME_CAPTURE_RETENTION_DAYS` or `capture.retention_days` in `config/loome.json`) are pruned automatically on review and opportunistically once per day.
- Sessions in `loome`, project repos (`.loome/config/`), and mapped business repos (`local/repos.json`) are reviewed by default. Runs under the `bot` environment profile are skipped for now.

## Labels

Every decision carries three labels:
- `type`: `product` | `technical` | `process` (for mixed decisions, the primary type of what the user's words decide).
- `scope`: `loome` | `project` | `person`.
- `repos`: affected business repos by their registry name.
- `decision_origin` (optional, backwards-compatible): `user_override` (user replaced an AI recommendation) | `user_authored` (user-initiated decision) | `ai_recommended` (user accepted an AI default; retained as a low-weight foldable audit trail in context recall and periodic Check/rule extraction).

## CLI

```bash
python3 ~/.loome/install/loome.py decisions status
python3 ~/.loome/install/loome.py decisions review [--format json|markdown]
python3 ~/.loome/install/loome.py decisions record --ledger-id <id> --type <t> --scope <s> --title "…" --decision "…" [--origin user_override|user_authored|ai_recommended] [--append-verbatim <ref>] […]
python3 ~/.loome/install/loome.py decisions mark-reviewed <id> [<id> …] [--outcome already_recorded|non_decision|skipped]
python3 ~/.loome/install/loome.py decisions prune [--days 90]
python3 ~/.loome/install/loome.py decisions apply-labels --manifest <file.json> [--dry-run]
```

- `record` always copies `user_words` byte-for-byte from `ledger.jsonl` by `--ledger-id`; it has no flag to supply a paraphrased quote.
- `review` pairs each unreviewed turn with its preceding assistant message (and a snippet of the following assistant reply), attaches conservative dedupe hints (short replies are never auto-dismissed by substring match alone), and audits the store's `project=loome` decision records for agent deferrals and non-agent records missing `user_words`.

## Host coverage

- **Covered automatically via `core/hooks/pointers.json`:** every host adapter that maps `session_start`, `user_prompt_submit`, and `stop` (and optionally `post_tool_use` for structured question tools).
- **Gap:** hosts without a loome adapter yet cannot register the capture hooks automatically; once an adapter maps `session_start`, `user_prompt_submit` and `stop` to its hook format, it inherits the full loop with no changes here.
