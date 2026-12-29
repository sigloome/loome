# UI review standard

Updated: 2026-11-26. Applies to UI design, review and development self-check; also follows the [general review standards](standards.md) and business repository conventions.

Sources: general requirements confirmed in a dialog review on 2026-10-12; "new UI defaults to consistency with existing similar components" was added by a user requirement on 2026-10-20; "general components follow the project's existing components" and "do not use special characters as icons" were confirmed by the user on 2026-10-22. The rules below belong to UI review; the copy, headcounts and items per page of a specific requirement are still set by the requirement. The sections "Display format of the same field" and "Page data sources" are local supplements confirmed by the user during a manual acceptance on 2026-10-21, with no corresponding public standard.

## Verification in the real surface

Every UI-related change — including chat bot messages, emails and notifications — and every issue, bug report, or requirement raised on or specifying a UI/user-visible surface (even when fixed in backend, config, or DB/data migration; D-42c54d5c) is verified in the real surface with proof before review passes: [SKILL.md](../SKILL.md) UV-1 and UV-2.

## Page-level basis

Page-level layout, blocks, fields and copy follow the design (the node registered in the iteration entry, including an Agent first draft) and the PRD breakdown in the UI chapter of the tech design, checked page by page per [pixel comparison against designs](design-comparison.md). "Consistent with existing similar components" below applies only to general components and interaction details and cannot replace the page-level comparison; deviations go into the improvement proposal table.

## Dialog layout and height

A dialog is centered horizontally and vertically, with a total height of at most `750px`; it also fits the viewport height and keeps a safe margin above and below, and the action buttons are always visible.

- The height limit includes the title, body, pagination and action area, not only the body or table height.
- When content is too long, handle scrolling in the body or list area; pagination and the action area stay visible and operable.
- Check short content, long content and a smaller viewport, confirming nothing overflows, no button is covered, and there is no unnecessary blank space above or below.

## Visual consistency and component reuse

New or modified UI is by default consistent with the same or similar components already in the project, including control types, layout, heading levels, colors, labels, confirmation dialogs, and read-only, disabled and loading states; prefer reusing existing components, theme colors, fonts and spacing. Deviate only when the requirement, the design or the user says so explicitly, and cite that statement in the implementation notes and the review conclusion; general components are an exception, where the existing component is kept even if the design differs (see below). This corresponds to [Nielsen usability heuristic 4, "Consistency and standards"](https://www.nngroup.com/articles/ten-usability-heuristics/).

- Compare against existing similar pages or components when checking how headings, body text, helper text, labels, buttons and tables are displayed.
- Keep the project's existing information hierarchy and emphasis, avoiding new color, font-weight or spacing rules without need.
- When adding or overriding styles, confirm that existing component capabilities cannot meet the need, and explain the purpose and necessity of the difference.
- General components (toast messages, centered dialogs, bottom sheets, etc.) follow the project's existing components: when the design's similar component differs in style, position or way of closing from the existing component, keep the existing component and do not build a separate set for a single page, noting the difference in the requirement record. The page's business content (copy, fields, layout) still follows the design and the requirement.
- Do not use Unicode special characters (arrows, ticks, crosses, dots, such as "⇄", "›", "✓", "×") as icons: their shape, weight and alignment depend on the device font and are inconsistent across models. Always use icon images or icon components, preferring the icons in the design and already in the project; when a new icon is needed, take it from [Lucide](https://lucide.dev) (ISC) by default, and record the source and license in the repository.

The review conclusion cites specific components, file locations or page evidence, and explains the usage scenarios affected by the inconsistency or layout problem.

## Display format of the same field

When the display format of a field changes (for example, one line "institution · campus" becomes two lines, institution and campus), every place that displays the field must be checked against the new format, not only the pages the design drew.

- Search the source for the field name and the old way of concatenating it (such as `' · '`), and list each display location with its disposition.
- Locations that still keep the old format need a confirmed basis for the exception, written into the business spec; those without a basis count as omissions.
- At every location, check what happens when the field is missing: no `undefined`, `null` or stray separator appears.

## Page data sources

Distinguish the source of text in screenshots or walkthroughs: interface data, fixed front-end copy, or a fallback for empty data.

- For a name that looks like a placeholder (such as "Test Class"), first check whether the source hard-codes it, then check whether the interface or test data really has that name. State the source in the conclusion.
- When there is no real data (no class, no assignments, etc.), confirm the page shows the empty state the spec prescribes, not a hard-coded example name or residual data from the previous object.
- This section looks only at what the page displays; the cause of hard-coded data or fake-data fallbacks in code is reported under CR-6 and EH-3 of [behavior correctness](dimensions/behavior.md), without reporting twice.

## Explanatory text stays out of the UI

Put on the UI only text that helps users complete an operation or understand a result. Notes written for developers or reviewers (prototype nature, implementation mechanism, version scope) must not be used as UI copy, no matter whether they come from the PRD, a demo, the design, or were added by the developer. Basis: [Nielsen heuristic 8, "Aesthetic and minimalist design"](https://www.nngroup.com/articles/ten-usability-heuristics/); the local supplement was confirmed by the user on 2026-11-26 (prompted by "the search box is illustrative only" and "preview shows the first 20 courses" appearing under the admin preview).

Identification: go through each new or modified piece of UI text (i18n, hard-coded copy, empty states, notice bars, bubbles, grey text above and below previews) and see whether it falls into one of these classes.

| Class | Characteristics | Example |
|---|---|---|
| Prototype nature | illustrative, demo, local, placeholder, preview only | "Illustration only, ..." "The demo code cannot be scanned" |
| Implementation mechanism, data source | explains how data comes about, how it is truncated, what decides it | "Preview shows the first 20 courses" "Data comes from the lesson ledger" |
| Version scope, migration | this phase, not yet supported, merged from the former ... | "This list is merged from the former two lists" |
| Internal terms | system words users do not know, decision IDs | "Booked by order" "D-xxx" |

Handling:

- First ask: "If this sentence is removed, will the user take a wrong action or misread the result?" If not, delete it; if so, rewrite it as one sentence from the user's viewpoint, stating only the consequence and the way out, not the mechanism.
- When the explanation has value, write it into the tech design, the business spec or a code comment, not the UI.
- When copying copy from a PRD or demo, remove one by one the demo-shell notes (demo prompts, demo verification codes, "locally simulated", etc.); put doubtful ones in the improvement proposal table and do not add an explanation yourself.
- Hide the entry point of unbuilt features, and do not patch with "not yet supported" or "not open this phase" prompts, unless the requirement says otherwise.

## Async operation feedback

The loading state should cover the full async flow of the user's operation, with clear responsibility for starting and ending it; success, failure and early return all finish correctly. Prefer the project's existing loading mechanism.

- For multi-request operations, check how page state cooperates with the global request interceptor, so the loading state of this operation is not released early because one request or an unrelated response ended.
- After loading ends, restore the normal feedback mechanism, avoiding a leftover mask or later requests no longer showing loading; prevent duplicate submission according to the operation's risk.
- Verify consecutive requests, the relevant failure branches, early returns and repeated clicks; if a global loading mechanism is used, also verify unrelated responses and subsequent requests. Do not conclude the loading behavior is correct on the basis of mocking all state commits to empty functions.
- When globally shared state has concurrency limits, state the applicable conditions; do not by default require refactoring into a new state-management framework because of this rule.

## Empty results and confirmation behavior

Decide the empty-result interaction according to whether the operation will still cause a state change, and obey the confirmed requirement.

- When there is nothing executable and no state will change, prefer a clear prompt, avoiding meaningless confirmation and write requests.
- Even if the current list is empty, if confirming still saves configuration or changes later behavior, keep the confirmation the requirement asks for; do not decide whether to skip it merely by record count.
- Clearly distinguish loading, a legitimately empty result, request failure and invalid response; erroneous or missing data must not be treated as zero results.
- Verify that an empty result does not mistakenly execute follow-up operations, and also verify that empty-result branches with state changes can still be confirmed or cancelled. If this conflicts with an existing requirement, clarify first and update the business contract; do not use this standard to override a product decision directly.
