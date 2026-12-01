# From a product prototype to a released product

A product manager builds an annotated, runnable prototype directly in the real business repos, then hands it to engineering, which builds the product on its normal branches and releases it. This doc is the flow; the product manager's working rules are the `product-manager` profile ([profiles/product-manager/](../../../profiles/product-manager/README.md)). Asked for in the PM demo work (Q11: "add a flow where we turn the pm demo to a real product to be released"; Q26: "prototype and engineer branch should be seperate").

```mermaid
flowchart TD
  A[Iteration created in phase prototype] --> B[proto/name branch in each business repo touched]
  B --> C[Prototype, annotations, product and technical decisions, acceptance cases]
  C --> D{Product decisions all settled? acceptance cases written?}
  D -- no --> C
  D -- yes --> E[Handoff: gate advance prototype to selected]
  E --> F[Engineer: feature branch from the repo's usual base]
  F --> G[Normal engineering phases: prepared ... merged]
  G --> H[Release]
  B -. never merged .-x F
```

## Branches

- The prototype lives on `proto/<name>` in each business repo it touches. `<name>` is the requirement's name as the product manager gives it (a short string, the same in every repo). It starts from the repo's main branch unless the project or the user names another start point.
- **A prototype branch is never merged into an engineering branch** (feature, integration, release or main branches), and no engineering branch is merged into it except its start point when it is refreshed. It is a reference, not a base.
- Changes that exist only to make the prototype run or show (local-only login skips, mock data, review markers) stay on the prototype branch, unless the project has decided to keep a given kind in the product (for example stable component IDs kept during development).
- Pushing a prototype branch to a shared remote is outward-facing: ask first, as for any push.

## Records

The iteration exists from the start, in phase `prototype` (status `draft`):

```bash
python3 -B <loome>/core/delivery-workflow/delivery.py data update <iteration> --set phase=prototype --status draft
```

While prototyping, the product manager's agent records, linked `applies_to` the iteration:

| What | Record | Binding after handoff? |
| --- | --- | --- |
| a product rule or choice | decision, `type: product`, `stage: prototype` (derived from `repos: ["<repo>:proto/<name>"]`); `proposed` while open, then `decided` or `rejected` by the product owner | yes: engineering builds it as decided (promoting it to a new `stage: dev` record via `promotes`, never editing the prototype record's stage); a change is a new product decision that supersedes it, decided by the product owner |
| a suggestion about how to build it (data shape, API, component, state) | decision, `type: technical`, `stage: prototype`, left `proposed` | no: provisional, the engineer's call (adopt via a `stage: dev` decision that `promotes` it, or replace with `supersedes`/`revises`) |
| acceptance cases | the iteration's `acceptance` list (`AC1`, `AC2`, …; [tests.md](tests.md)) | yes: they become the tests that define done |
| the prototype itself | the `proto/<name>` branches, and the review entry (an annotated preview page or recording) in the iteration's `designs` | as a reference only: its code, components, state and request shapes may be rewritten or discarded |

The word mapping for a product manager's own skill (产品未决, 研发核验 and so on) is in [iteration-record.md](iteration-record.md), "Product and technical decisions".

### Autonomous technical choices during prototyping

**No technical-only decision is brought up to the product manager during prototyping.** When the agent encounters a meaningful technical-only problem (one that does not change product behaviour or rules, e.g. state container, storage shape, caching, API adapter):

1. Survey the viable candidates automatically without interrupting the product manager.
2. Pick one provisional solution (`chosen`) designed behind a clean boundary so switching to another candidate later is inexpensive.
3. Record a `decision` with `type: technical`, `stage: prototype`, `status: proposed`, `chosen`, `candidates` (at least two objects, each with `name` and `comparison`, noting trade-offs and switch cost; or `skip_reason` when only one option exists), and link it `applies_to` the iteration.
4. Keep it `proposed` through handoff (`gate advance … --phase selected` refuses a `stage: prototype` technical decision marked `decided`, and refuses an autonomous `chosen` decision missing candidate comparisons). After handoff, engineering adopts it via a `stage: dev` `promotes` decision or switches to another candidate via `supersedes`/`revises`.

## Handoff

The handoff is the move from `prototype` to `selected`. Write the evidence file on the prototype's requirement:

```json
{"requirement_id": "<iteration>", "phase": "selected", "branches": ["proto/<name>"],
 "evidence": {"handoff": {"status": "passed", "evidence": "<review entry or handoff page>",
                          "prototype_branch": "proto/<name>", "acceptance_cases": 5,
                          "open_product_decisions": 0}}}
```

```bash
python3 -B <loome>/core/delivery-workflow/delivery.py gate advance <iteration> --phase selected --evidence <file> --by <who>
```

`gate advance` refuses while the iteration has no acceptance criteria or a product decision linked to it is still `proposed`, whatever the file says. Open product questions and product TBDs are answered or rejected by the product owner first (zero open product TBDs before handoff); "decide before release" is not an answer, it is a product decision with a date.

Handoff specs and "copy to AI" summaries also include a mandatory two-column **Change Attribution List** (`Requested` / `Self-added`, writing `None` when empty) so engineering can tell what the product owner asked for from what the agent added on its own. Keep the prototype's product UI clean: never inject explanatory micro-copy or demo badges inside the real product UI itself—put all annotations in the external review shell or handoff list. When distilling review corrections back into skills or rules, classify each correction first as a one-off requirement change, a scenario rule, or a standing preference, and persist only scenario rules and standing preferences at their matching scope.

## Engineering

From `selected` the normal lifecycle runs ([stages.md](stages.md)), on the repo's normal feature branch, created from the repo's usual base, never from `proto/<name>`.

- **Binding:** decided product decisions and the acceptance cases. A conflict between the prototype's behaviour and an acceptance case is settled by the acceptance case. A product decision that cannot be built as decided goes back to the product owner as a new proposed product decision; engineering does not change it alone.
- **Provisional:** technical decisions (`stage: prototype`, `status: proposed`). For each, the engineer either marks it `rejected` or records a new `stage: dev` technical decision (with a `reason` when changing it), linked to the iteration: one that `promotes` it when adopted unchanged, `supersedes` it when replaced whole (the old one then drops out of queries), or `revises` it when part of it stands (and marks the old prototype decision `decided` for the adopted part, keeping its `stage` unchanged). Before `planned`, none of the iteration's technical decisions is still `proposed`: for an iteration that came through the handoff, `gate advance … --phase planned` refuses otherwise.
- **Prototype code:** read it, and copy what fits; copied code goes through the same review and tests as new code on the feature branch.
- Release, acceptance by a person and completion follow [stages.md](stages.md) unchanged.

## Checks

| ID | Passes when | When | Level |
| --- | --- | --- | --- |
| PF-01 | prototype work is on `proto/<name>` branches only, and no `proto/` branch is merged into, or used as the base of, an engineering branch | prototype and engineering | must |
| PF-02 | every product rule the prototype shows is a product decision or an acceptance case linked to the iteration; a rule shown only in the prototype is undecided | before handoff | must |
| PF-03 | the handoff passed `gate advance … --phase selected` | starting engineering on a prototype | must |
| PF-04 | engineering changed no decided product decision on its own; changes went back to the product owner as new proposed product decisions | engineering | must |
| PF-05 | every technical decision from the prototype is settled (`promotes` / `supersedes` / `revises` in `stage: dev`, or `rejected`) with a `reason` when changed before `planned` | engineering, plan | must |
| PF-06 | no technical-only decision was surfaced to the product manager during prototyping: each meaningful technical-only choice was surveyed autonomously, picked for easy switching, and recorded as `type: technical`, `stage: prototype`, `status: proposed` with `chosen` and `candidates` comparisons | prototype | must |
| PF-07 | the handoff spec and any "copy to AI" export carry a two-column Change Attribution List (`Requested` / `Self-added`), writing `None` when a column is empty | handoff | must |
| PF-08 | zero open product TBDs remain: no linked `type: product` decision is `proposed` and no unresolved product TBD appears in the handoff spec or review shell | before handoff | must |
| PF-09 | UI restraint: no explanatory micro-copy, review hints, or demo badges were added inside the real product UI itself; all annotations live in the external review shell or handoff list | prototype and handoff | must |
| PF-10 | feedback distilled into skills or rules was classified first as one-off requirement change, scenario rule, or standing preference, persisting only scenario rules and standing preferences at their matching scope | after review / feedback | must |
