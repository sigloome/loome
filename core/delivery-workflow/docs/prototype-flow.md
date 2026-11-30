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
| a product rule or choice | decision, `type: product`; `proposed` while open, then `decided` or `rejected` by the product owner | yes: engineering builds it as decided; a change is a new product decision that supersedes it, decided by the product owner |
| a suggestion about how to build it (data shape, API, component, state) | decision, `type: technical`, left `proposed` | no: provisional, the engineer's call |
| acceptance cases | the iteration's `acceptance` list (`AC1`, `AC2`, …; [tests.md](tests.md)) | yes: they become the tests that define done |
| the prototype itself | the `proto/<name>` branches, and the review entry (an annotated preview page or recording) in the iteration's `designs` | as a reference only: its code, components, state and request shapes may be rewritten or discarded |

The word mapping for a product manager's own skill (产品未决, 研发核验 and so on) is in [iteration-record.md](iteration-record.md), "Product and technical decisions".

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

`gate advance` refuses while the iteration has no acceptance criteria or a product decision linked to it is still `proposed`, whatever the file says. Open product questions are answered or rejected by the product owner first; "decide before release" is not an answer, it is a product decision with a date.

## Engineering

From `selected` the normal lifecycle runs ([stages.md](stages.md)), on the repo's normal feature branch, created from the repo's usual base, never from `proto/<name>`.

- **Binding:** decided product decisions and the acceptance cases. A conflict between the prototype's behaviour and an acceptance case is settled by the acceptance case. A product decision that cannot be built as decided goes back to the product owner as a new proposed product decision; engineering does not change it alone.
- **Provisional:** technical decisions. For each, the engineer either marks it `decided` (taken over) or `rejected`, or records a new technical decision with a `reason`, linked to the iteration: one that `supersedes` it when it is replaced whole (the old one then drops out of queries), or one that `revises` it when part of it stands (the old one is then marked `decided` for that part). Before `planned`, none of the iteration's technical decisions is still `proposed`: for an iteration that came through the handoff, `gate advance … --phase planned` refuses otherwise.
- **Prototype code:** read it, and copy what fits; copied code goes through the same review and tests as new code on the feature branch.
- Release, acceptance by a person and completion follow [stages.md](stages.md) unchanged.

## Checks

| ID | Passes when | When | Level |
| --- | --- | --- | --- |
| PF-01 | prototype work is on `proto/<name>` branches only, and no `proto/` branch is merged into, or used as the base of, an engineering branch | prototype and engineering | must |
| PF-02 | every product rule the prototype shows is a product decision or an acceptance case linked to the iteration; a rule shown only in the prototype is undecided | before handoff | must |
| PF-03 | the handoff passed `gate advance … --phase selected` | starting engineering on a prototype | must |
| PF-04 | engineering changed no decided product decision on its own; changes went back to the product owner as new proposed product decisions | engineering | must |
| PF-05 | every technical decision from the prototype is `decided` or revised with a `reason` before `planned` | engineering, plan | must |
