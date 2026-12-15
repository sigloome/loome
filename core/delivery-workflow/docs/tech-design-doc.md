# Technical design documents

How to write the technical design for one iteration or one larger requirement: drafting order, how to split it into documents, the UI chapter, when to draw a diagram, and how to compare options for key decisions.

Drafts live in the iteration's folder (see "Technical design index" in [iteration-record.md](iteration-record.md)). Once final, the body moves into the owning business repo's specs; the iteration record keeps only links.

## Drafting order

**Break down the PRD first, then design the data model, interfaces and contracts.** For a design item with pages, first write the UI chapter from the PRD, the prototype and the design file (pages, structure list, flow, fields per page). Then design the data model, decision logic and interfaces from it. Do not fix data and interfaces first and work backwards to the pages.

Before the contract is final, check every row of the UI chapter's "field sources": every field a page needs can be read from the contract. Add a missing field to the contract, or put it in the improvement-proposal table with its reason. Leave no gaps.

## Write for people

A design doc is for people to review and build from. Let them see the whole picture first, then look up details as needed.

1. **Overview first, details after.** Every document at every layer opens with an overview: one overview diagram or flowchart plus a short note on the key points, so readers can choose what to read next. Details are supplementary; read them when needed.
2. **Explain with diagrams and tables, not long prose.** Prefer diagrams for structure, flows and table relations. Use tables for item-by-item comparisons. Do not describe the same thing in several places.
3. **One topic per document; keep it short.** Split a document that has only details and no overview, or that is too long to read in one go.
4. **Structure diagrams must show who calls what.** Organise them as "caller → capability → downstream dependency", with the purpose on each arrow. Do not just list capabilities as a pile of boxes.

## Splitting into documents

1. **Three layers: overall document, area overviews, key-item documents.** The overall document is the single entry point; it covers the overall structure and what changes this time. When there are many design items, group them by area (business line or module group), with one overview per area. Each key item (design item) gets its own document with the details and key structural changes. With few items (about 5 or fewer), skip the area overviews and link from the overall document straight to the item documents.
2. **Expand only what is important, risky, complex or likely to change.** Simple, routine parts get one line in the overall document. Do not create sub-documents just to fill the set.
3. **Cross-module conventions are defined once, in the overall document** (idempotency, error codes, lock order, naming and so on). Sub-documents reference them.
4. **The overall document gives the outline, not everything.** It covers three things only: the main areas changed this time, the flows involved, and the key points of each flow. Its overall structure diagram marks new, changed and unchanged parts. Full lists (all design items, cross-area conventions, all decisions, the risk table) go in the appendix; the overall document keeps only the most important few and links there.
5. **Keep open items in the document.** Parts that wait on another party or another iteration are written as usual, marked "waiting on <party>, no conclusion yet" with the scope they affect. Do not delay drafting because of them.

### Overall document chapters

The table is what the overall document and its appendix cover together. The body holds only "Overall structure", "Main flows" (one diagram plus three to five key points per flow), the data-change diagram, and the most important decisions and risks. Everything else goes in the appendix.

| Chapter | Content | Diagram |
|---|---|---|
| Status and reading guide | status, update date, table of sub-documents, research it relies on | |
| Background, goals and non-goals | what is in scope and what is not | |
| Current state and constraints | verified current state, hard constraints | |
| Overall structure | system and external parties, clients and services; mark new and changed parts | structure diagram (required) |
| Main flows | one main line through the modules | per "Diagrams" |
| Data change overview | new and changed tables and relations | global ER diagram when 2 or more related tables |
| Cross-module conventions | rules shared by the sub-documents | |
| Key decisions | one row each: conclusion, deciding reason, link to sub-document | |
| Release, migration and rollback | order, switches, how to roll back | flowchart when there are many dependencies |
| Risks, unverified items, open decisions | summary; details in each sub-document | |

### Area overview chapters

An area overview is only an overview. Keep it short; all details link to the item documents.

| Chapter | Content | Diagram |
|---|---|---|
| Scope and grouping reason | what this area covers and what not; why these design items are grouped | |
| Flow and key items | the area's main flow, with each key item's place on it | flowchart or sequence diagram (required) |
| Key items | one row per item: why it is key, what we do, what happens as a result, link to item document | |
| Tables and relations | new and changed tables in this area and how they relate | ER diagram when 2 or more related tables, plus a table giving each table's purpose |
| Area conventions | rules shared only within this area; cross-area rules go in the overall document | |

### Key-item document chapters

Each key item (design item) gets its own document. Open with a few lines: its place in the area flow, why it is key, and the conclusion. When it is complex, add a flowchart or sequence diagram for the item. Then the chapters below.

| Chapter | Content |
|---|---|
| Problem and scope | what this item solves and what not |
| Conclusion | conclusion and status first (proposed / decided, with decision ID) |
| Current state | existing logic for the same or a similar job, with code locations, or "none found" and where you looked; what the design reuses and each difference with its basis; behaviour the PRD and decisions leave unspecified keeps this (`EB-1`..`EB-4` in `<loome>/core/rules/change-scope.md`) |
| UI | required for items with pages; see "UI chapter"; for items without pages, write "none" and why |
| Design | structure, flow, data model, interfaces, failure handling; diagrams per "Diagrams"; data and interfaces follow the UI chapter |
| Data changes | change table, migration and rollback, handling of existing data |
| Option comparison | only for key decisions; see "Option comparison" |
| Risks, unverified items, open decisions | |

A chapter with no content says "none" and why; do not delete chapters. When the decision maker asks for open decisions in a separate document, the "Open decisions" chapter keeps only a pointer.

### UI chapter

An item with pages (customer-facing pages, admin pages or previews) must have a UI chapter, placed before "Design". Sources, by priority: the PRD and prototype (demo); the design file registered in the iteration entry (including agent first drafts); similar pages in the existing admin.

| Section | Content |
|---|---|
| Structure list | for each page: blocks and their positions, full page or drawer, tabs, entry points, where preview and save buttons go; each item names its source (PRD section, demo page, design file node) |
| Flow diagram | navigation between pages, dialogs and drawers, where save leads, links between pages; Mermaid `flowchart` |
| Field sources | for customer-facing pages and admin previews, list each field as "design field → interface field", as a check only, not as the basis for writes; for admin forms write "fields follow PRD chapter x" and list only deviations |
| Improvement-proposal table | required; write "none" if there are no proposals; see below |

The **improvement-proposal table** collects every point where we do not follow the PRD or design file, or where the PRD or design file has a problem. The user decides them in a batch, and each decision is recorded as `D-xxx`. Until then, build per the PRD.

| ID | Source | Layer | PRD / design file says | Problem | Proposal | Reason | Impact | Status |
|---|---|---|---|---|---|---|---|---|
| UP-1 | design review / design file conflict / found during development | function and rules / information structure / interaction detail | | | | | | open / D-xxx |

1. **The three layers set how much may change.** Function and rules follow the PRD and are not changed by proposals. Information structure follows the PRD by default; improvements may be proposed. Interaction details may be improved, following the similar patterns in the existing admin.
2. **What to check against.** Check the PRD and demo against [Nielsen's 10 usability heuristics](https://www.nngroup.com/articles/ten-usability-heuristics/), consistency with the existing admin, path length, and edge states (empty, loading, error, no permission). Also mark text in the PRD and demo that is written for developers or reviewers (illustration, demo notes, how it is implemented, this release's scope); it does not go into page copy. The test: without this sentence, would the user act wrongly or misread the result? If not, leave it out. If so, rewrite it as the consequence and way out, from the user's view.
3. **Design file conflicts go in this table too**, with source "design file conflict". When the design file disagrees with the PRD or an existing decision, record it first; it does not block development.
4. **Problems found during development are added to the same table**, with source "found during development". Write it down and keep developing; do not wait. Raise them with the user together when done. Marking something "tentative" in a report or code comment does not count as raising it.

## Diagrams

A diagram is required when any row below applies. Otherwise use a numbered list or a table; do not draw for its own sake.

| Content | Trigger | Diagram |
|---|---|---|
| Calls between clients, services or external systems | 3 or more parties, with an order | sequence diagram `sequenceDiagram`, one scenario per diagram |
| Processing with decisions | 2 or more decision points, or 5 or more steps with a branch or loop | flowchart `flowchart` |
| State changes of a document or entity | 4 or more states, or transitions that go back or have several entries | state diagram `stateDiagram-v2`, plus a "state × action" table |
| Database changes | 2 or more related tables | ER diagram `erDiagram` |
| System and external parties, split of clients and services | required in the overall document | `flowchart` with `subgraph` |

1. **Linear steps by a single actor are a numbered list, however many steps.**
2. **ER diagrams show only primary keys, foreign keys, relation fields and key business fields**, not every column. Mark new and changed tables with colour or a label.
3. **A change to a single table gets a change table, not a diagram**: field, type, add / change / remove, purpose, default and handling of existing data.
4. **Every database change states the migration steps, how to roll back, and the impact on existing data and large tables**, with or without a diagram.
5. **Diagrams are Mermaid inside the document.** No other drawing tools, no screenshots instead. Every diagram has a title; split a cluttered diagram into several.
6. **One diagram's source is at most 2000 characters**; split it if longer (code hosting platforms may not render very long diagrams).

## Option comparison

1. **Only key decisions need an option comparison.** Key means: hard to roll back, costly, clearly risky, or affecting several modules. Before drafting, list the key decisions for the decision maker to review.
2. **At least two options; "keep as is or do nothing" counts as one.** When only one option is feasible, state which hard condition ruled out each of the others.
3. **Research covers two kinds of evidence:** how related open-source projects or the industry do it, and related existing logic in the project (with code locations). The full research goes in a research document; the design doc holds only the concluding comparison table and links to it.
4. **Hard conditions get their own table**, with pass or fail only and no bold. An option that fails is dropped and does not enter the comparison table.
5. **One comparison item per row in the comparison table.** Each cell states a fact or number and says whether it was measured, read from code, or inferred. Bold the better cell in a row; when tied or not comparable, bold nothing.
6. **Do not count bold cells or add up scores.**
7. **After the table, one paragraph of conclusion:** which option is chosen; which rows decided it; which worse rows were accepted; when the runner-up would be the better choice.

Example (illustrative content):

| Item | Keep as is | Option A | Option B |
|---|---|---|---|
| Response time for a batch of 200 | times out (measured) | **returns or switches to "processing" within about 20 s** (inferred) | returns at once, result by polling (inferred) |
| New dependencies | **none** | **none** | needs a workflow engine |
| Can resume after failure | no | yes | yes |

## After review

To publish a reviewed doc to the project's document platform, follow that platform adapter's `docs-sync/` guide (for example `adapters/<tool>/docs-sync/README.md`).

## Front-end task cards and the gate

Identify the [speed matrix](speed-rubric.md) rows for every designed page and API, including API-only work. Specify the usable state, response boundary and basis for cold and warm budgets.

Each front-end task in the plan gets a task card whose acceptance says "compare against <node>", pointing at a UI chapter node or design node. The `planned` gate checks the cards; see [frontend-task-card.md](frontend-task-card.md) and [stages.md](stages.md). The checker accepts "compare against" or "对照".

## Sources

Public practices each rule draws on (checked 2026-11-16). The diagram trigger numbers and "bold the better cell" have no public source found; this convention sets them itself.

- "Write for people" and the three-layer split come from feedback on a design review (2026-11-17); no separate public source.
- Layered refinement, expanding only important parts, central cross-cutting conventions: [arc42](https://docs.arc42.org/section-5/) sections 5, 6, 8, 9.
- Structure diagrams cover only the top two levels, with ER diagrams for the data model: [C4 model](https://c4model.com/diagrams).
- Usability checks in the UI chapter: [Nielsen Norman Group, 10 usability heuristics](https://www.nngroup.com/articles/ten-usability-heuristics/). "Break down the PRD before the contract" and the improvement-proposal table come from a manual-test retrospective of a past iteration (2026-11-20).
- Option comparison is one of the most important chapters; do not paste whole table schemas: [Design Docs at Google](https://www.industrialempathy.com/posts/design-docs-at-google/).
- Alternatives, prior art, impact of not doing it: [Rust RFC template](https://github.com/rust-lang/rfcs/blob/master/0000-template.md). Migration and rollback as fixed questions: [Kubernetes KEP template](https://github.com/kubernetes/enhancements/tree/master/keps/NNNN-kep-template).
- Candidate options, pros and cons, decision outcome, no scoring: [MADR](https://adr.github.io/madr/).
- How much one diagram holds, and splitting diagrams: [Google technical writing course](https://developers.google.com/tech-writing/two/illustrations).
