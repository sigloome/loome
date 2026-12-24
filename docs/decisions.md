# Decision record

loome's own decisions are **store records of project `loome`** (kind `decision`, `project=loome`), not Markdown files. They sync with the other shared records to the workspace repo's `main` branch, at `.loome/projects/loome/records.loome.jsonl`, so every environment sees the same set. Only confirmed decisions are recorded. Research and alternatives stay in the workspace that started the research, not in a decision record.

Each record carries a `title`, the `decision` (the agent's summary), `decided_at`, `decided_by`, the labels below and `user_words` (the user's own words, "用户原话"). Records imported from the former topic files also carry `source` (`docs/decisions/<file>.md#<anchor>`, the file they came from) and `legacy_heading` (the original `## <date> (<title>)` heading).

## Query

```bash
python3 <loome>/core/delivery-workflow/delivery.py data q --kind decision --project loome --text "<words>"
python3 <loome>/core/delivery-workflow/delivery.py data get <ref>
```

`--text` matches the title, decision, `user_words` and `legacy_heading`. Add `--type`, `--scope` or `--repo` to filter by label.

**A section cited elsewhere** as `docs/decisions.md <date> (<title>)` or `(decisions.md, "<date> (<title>)")`: query with `--text "<title>"` (or the whole `<date> (<title>)`), then `data get` the match. Those citations stay as written; they remain findable by title.

## Record a new decision

When the user makes or changes a decision in a conversation, record it on the spot and quote their reply verbatim in `user_words`, neither rewritten nor translated: research and state are easy to redo, but what the user said and why it was decided is hard to reproduce. The decision is the agent's summary of those words; when the two differ, the words win, and the decision and the affected docs and skills are corrected.

```bash
python3 <loome>/install/loome.py decisions record --ledger-id <id> --type <t> --scope loome --title "…" --decision "…" [--origin user_override|user_authored|ai_recommended] [--repo <name>]
```

`--ledger-id` copies the quote from the capture ledger by ID, so it is never paraphrased; `scope=loome` records get `project=loome` automatically. Without a ledger entry, `delivery.py data add decision --project loome --type … --scope loome --title … --decision … --set user_words=…`. To revise a decision, add a new record and link it (`data link <new> supersedes <old>`) or `data update` the old one. Skill `reviewing-decisions` does the batched review and recording.

A `project=loome` record reaches the workspace repo only through a central place on this machine. When none holds the `loome` project yet (no `central_dir` in the environment record, or no `.loome/projects/loome/` in it), `record` prints a `NOTE:` that the record stays on this machine until you run `loome sync --central-from <workspace repo>`. `--scope loome` always sets `project=loome`; a different `--project` is replaced, with a warning.

## Labels

Every decision carries (2026-11-30, "decision labels and the capture loop"):

- `type`: `product` (what loome or the project does, scope, user-visible behaviour, policy), `technical` (how it is built: layout, formats, mechanisms, tooling) or `process` (how work, reviews and records run). Mixed decisions stay one record whose primary `type` is what the user's words decide.
- `scope`: `loome` (shared harness), `project` (project repo and store) or `person` (user-managed env repo).
- `repos`: affected business repos by registry name, omitted when none.
- `decision_origin` (optional): `user_override` (user rejected or replaced an AI recommendation), `user_authored` (user-initiated decision) or `ai_recommended` (user accepted an AI default; kept as a low-weight, foldable audit trail during context budget truncation and periodic Check/rule extraction). Existing records without `decision_origin` remain valid and neutral-weighted.

Relabel a batch with `loome.py decisions apply-labels --manifest <file.json>`.
