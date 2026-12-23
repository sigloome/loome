# Iterations and decisions as records

How to keep a long-lived, traceable record of a work item (an epic, requirement, feature, bug, improvement, chore or task in the unified `work_item` tree) and the business decisions made during it. Decisions, open questions and checked assumptions are records linked to `WI-` records. Raw chat/channel provenance lives on linked private `feedback` (`FB-`) sidecar records (`FB- --sources--> WI-`). Read and write them only with `loome data` (`core/store/README.md`), run as `delivery.py data …`.

## What goes where

| Workspace iteration folder | loome |
| --- | --- |
| `index.md` overview: name, period, platform link, requirement, status, summary, next step, blockers | the `work_item` record (`WI-`, `type: epic\|feature\|bug\|improvement\|chore\|task`): `title`, `status` (12 unified states: `intake`, `needs_info`, `deferred`, `ready`, `in_progress`, `verifying`, `released`, `done`, `declined`, `duplicate`, `cancelled`, `archived`), `visibility`, `parent`, `phase`, `period`, `external_refs`, `summary`, `next_step`, `blockers` |
| "requirement sources" rows | iteration `sources_of_truth`: a list of `{"kind": "prd" \| "design" \| …, "ref", "version", "date", "state"}`. A design row names the design file and node and whether it is final or an agent draft; a part with no design says so and why (for example "PRD does not require it") |
| scope: in, out and why, dated changes | iteration `scope` (`in`, `out` with reasons, `changes` with dates) |
| Q&A and decisions | `decision` records (below) |
| assumptions and checks | `note` records with `note_type: verification` (`assumption`, `result`: holds / overturned, `evidence`, `checked_at`), linked `applies_to` the iteration. They stay on this machine; anything others need goes into a decision or the repo's spec |
| dependencies and external constraints | iteration `dependencies` (with source and check date) |
| technical design index | iteration `designs`: item → document link. Design text lives in the business repo |
| release result and leftovers | iteration `release`: date, user-visible changes, leftovers and where each went; or a `release` record linked `ships_in` |
| agent-drafted designs | registered in `sources_of_truth` like a final design (`state: agent draft`) and used as the comparison baseline for UI checks. Where a draft conflicts with an earlier decision, add a row to the improvement-proposal table of the design's UI chapter ([tech-design-doc.md](tech-design-doc.md)); it doesn't block development, and the user decides after the work whether to change the draft or the code |
| per-requirement working files (`gate-evidence.json`, drafts) | the folder named by the iteration's `workdir` |

Imported iterations keep their old folder name and decision numbers in `legacy`, so `delivery.py data get <iteration>/D-<number>` still resolves. Output shows them as `number` and `full_number`: cite a decision by its `number` (`D-<n>`), never by loome's alias when it has one.

## Decisions

A decision is a `decision` record:

| Field | Meaning |
| --- | --- |
| `title` | the question in one line |
| `status` | `proposed` (asked, not answered), `decided`, `rejected` |
| `type` | who has the final say: `product`, `technical` or `process` (for mixed decisions, the type of what the user's words decide). Optional; records from before the labels have none (`q --type none` lists them) |
| `scope` | where it is kept: `loome` (the shared harness), `project` (the project repo and its store) or `person` (the user's env repo). One label, unlike `scopes` |
| `question`, `recommendation` | what was asked and the agent's recommendation with its reason |
| `decision`, `decided_by`, `decided_at` | the answer, one named decider (never "everyone agreed"), the date |
| `user_words` | the decider's reply verbatim, when the decider is the user |
| `source` | optional capture provenance `{host, session_id, turn_id, ts, ledger_id}` when recorded from the capture ledger |
| `repos`, `scopes` | the affected business repos (`<repo>` or `<repo>:<branch>`) and `<repo>:<path glob>` (or `<repo>@<branch>:<path glob>`) it constrains, so reviews can find it by path and validate its `stage` |
| `stage` | lifecycle stage: `prototype` (made while building a prototype on `proto/<name>`), `dev` (on engineering feature/fix branches), or `online` (released / on `main`/`master`/`release/*`). Derived from or validated against branches in `repos`/`scopes`. Immutable once set on a decision: promote across stages by creating a new record and linking `promotes`, `supersedes`, or `revises` |
| `reason` | for a decision that `revises` or `supersedes` another: why the old one no longer holds |

### Product and technical decisions

The labels come from docs/decisions.md (loome decision records), "decision labels and the capture loop". Product and technical decisions move differently:

| `type` | Who decides | Lifecycle |
| --- | --- | --- |
| `product` | the product owner (a product manager, or the user) | `proposed` (open) → `decided` or `rejected`. A changed product decision is a new record that `supersedes` the old one. Binding on engineering once decided |
| `technical` | engineering | `proposed` means provisional: written during a prototype or by a product manager, a suggestion the engineer may replace. After the handoff ([prototype-flow.md](prototype-flow.md)) the engineer marks it `decided` or `rejected`, or records a new technical decision with a `reason` that `supersedes` it (replaced whole) or `revises` it (the old one then `decided` for the part that stands). For an iteration that came through the handoff, entering `planned` is refused while one linked to it is still `proposed` |
| `process` | whoever owns the process: the user for loome and the project, the person for their own setup | as for product decisions |

A product manager's skill may use its own words for these; they map as follows:

| Skill term | Record |
| --- | --- |
| 产品未决 / 待核定 (a product question still open) | `type: product`, `status: proposed`. Every one linked to the iteration is settled (`decided` or `rejected`) before the handoff: the prototype → `selected` gate refuses while any is open |
| 产品决定 (a product decision) | `type: product`, `status: decided` |
| 研发核验 (to be checked by engineering) | `type: technical`, `status: proposed`; the engineer settles it after the handoff |
| 验收用例 (acceptance cases) | the iteration's acceptance criteria; binding, like product decisions ([tests.md](tests.md)) |

To list them: `q --kind decision --linked <iteration> --type product --status proposed` (open product questions), `q --kind decision --linked <iteration> --type technical` (what engineering may still change).

Links: `applies_to` the `work_item` (`WI-`) it constrains; `promotes` an earlier-stage decision carried forward unchanged (`prototype` → `dev` → `online`); `supersedes` an older decision it replaces; `revises` one it narrows; `conflicts_with` one in force that it contradicts, until the user settles it (`delivery.py decisions` flags the pair).

```bash
python3 -B <loome>/core/delivery-workflow/delivery.py data add decision --title "…" --status proposed --project <slug> \
  --data '{"type": "product", "scope": "project", "question": "…", "recommendation": "…"}'
python3 -B <loome>/core/delivery-workflow/delivery.py data link <decision> applies_to <iteration>
python3 -B <loome>/core/delivery-workflow/delivery.py data update <decision> --expect-rev 1 --status decided \
  --data '{"decision": "…", "decided_by": "human:<username>", "decided_at": "2026-11-28", "user_words": "…"}'
```

To find what constrains a change: `q --kind decision --linked <iteration>` (add `--type product|technical|process` to keep one type), `q --kind decision --path <repo>:<path>`, `q --kind decision --repo <repo>`, or `q --kind decision --text <word>` (it searches the title, body, question, recommendation, decision and user_words). Superseded decisions drop out unless `--include-superseded`. Shape the output with the command's own flags, never a pipe, script or loop: `--brief` (number and full_number, or the alias for a record without a number; status, date, title, text and who revised it; `--clip N` sets the length, `0` keeps text whole), `--limit N` with `--offset N`, and `get <ref> <ref> …` for several records at once. When recording several decisions or links, run one command for each. A result with `revised_by` still matches but was narrowed later: read each reviser and keep only the part of the old decision it leaves standing.

These queries find candidates, not the answer. When asked which decisions constrain a change, report only the ones still in force that the change has to obey: each one would make the proposed approach wrong or change how it is built. Leave out decisions that are merely on the same topic, explain the background, or constrain neighbouring work. Name each reported decision's effect in one line; if you mention a replaced or background decision for context, say so and keep it off the final list. The same applies when the record is still Markdown: follow "被 D-x 取代", "取代 D-x" and "修订 D-x" in the status column before reporting a row.

## Rules

1. **Never rewrite a decision's content.** A changed decision is a new record that `supersedes` the old one. Status moves (proposed → decided) are updates; the store keeps every version.
2. **Each decision has a date and one decider.**
3. **Keep open and decided apart.** The agent's recommendation is not a decision. Mark it `decided` only after the person answers, and keep their words.
4. **IDs are never reused.** loome IDs are UUIDs with short aliases (`D-1a2b3c4d`); old `D-` and `Q-` numbers stay in `legacy` and stay the names people use (`number` in output).
5. **Only conclusions and where the evidence is.** Survey text, meeting or chat transcripts don't go in.
6. Record questions, recommendations and the user's decisions when they happen during requirement work, not at the end of the iteration.

## Questioning and domain-modeling practices

When a questioning practice (such as the workspace's `grilling`, not shipped in loome yet) or a domain-modeling practice runs during requirement work: each round's questions, recommendations and the user's decisions become `decision` records linked to the current iteration; facts a subagent checks become `verification` notes; settled terms go to the project glossary; ADRs go in the business repo they belong to, linked from the iteration's `designs`.

## What doesn't go here

- Current system behaviour, interfaces and acceptance criteria: the business repo's spec.
- Task progress, effort, owners: the task platform (mirrored on `task` records).
- Long-lived architecture decisions that outlast the iteration: an ADR in the business repo, linked from the iteration's `designs`.
- Term definitions: the project glossary.

## Sources

Practices borrowed (checked 2026-11-11):
- append-only, link the successor when replaced: Nygard's ADRs, MADR;
- one decider: DACI;
- what is out and why: Shape Up's no-gos;
- questions and answers in pairs, dated: spec-kit Clarifications;
- design separate from proposals: OpenSpec;
- assumptions and dependencies logged separately: the RAID log;
- release results as user-visible changes: Keep a Changelog.
