# Pixel comparison against designs

Updated: 2026-11-20. Applies to review and development self-check of changes that touch the UI: every page added or modified in this change that has a Figma design must be compared with the design page by page at pixel level, and places where the design conflicts with functionality must be raised; when a page facing C-end users has no design, record that in the requirement record.

## Sources

| Source | What was adopted |
|---|---|
| [Figma REST API: GET image](https://www.figma.com/developers/api#get-images-endpoint) | Export PNG by node, use `scale` to match the device pixel ratio |
| [pixelmatch](https://github.com/mapbox/pixelmatch) | Pixel-by-pixel comparison, color threshold (default 0.1), anti-aliasing detection, diff image output |
| [Playwright snapshot comparison](https://playwright.dev/docs/test-snapshots) | Fixed viewport, animations off, mask dynamic regions; the share of differing pixels is for reference only |
| Local addition | User requirement on 2026-11-20: compare all pages that have Figma; raise conflicts with functionality; write C-end pages lacking a design into the record. Difference classification and record format |

## Scope

- For every page added or modified by this change, every state the design drew must be compared: default, empty, loading, error, dialog or layer expanded, etc.
- C-end pages: pages facing end users such as parents and students, including mini-programs, H5 share pages and the user side of an App. Back-office and teaching-admin B-end pages without a design are reviewed only against the [UI standard](ui.md), and no separate record is required.

## Steps

1. **Mapping**: list "page or state <-> Figma node" (file key, node id, artboard width), with the source written as the requirement record or design link. Pages with no matching node are handled under "When a C-end page has no design".
2. **Export the design image**: export PNG by node, with `scale` set to the target device's pixel ratio (generally 2 for mini-programs and H5).
3. **Capture the implementation**: viewport width equal to the artboard, same pixel ratio; fonts loaded, animations and cursor blinking turned off; use data the same as or close to the design's where possible. For mini-programs use the developer-tool simulator, for web use a browser; for long pages capture the full page, or capture in segments by region.
4. **Align**: compare only after the two images have the same size. When content length differs so the heights differ, crop and compare by region (top bar, cards, button area, etc.), without stretching.
5. **Compare**: use pixelmatch or a similar tool (threshold 0.1, anti-aliasing detection on) to produce the diff image. Dynamic regions such as time, avatars and real prices may be masked, but the conclusion must state which areas were masked.
6. **Read the result**: classify every highlighted block in the diff image:
   - **Implementation deviation**: spacing, font size, color, corner radius, alignment, icon or copy not matching the design; handled as "must-fix" unless one of the two bases below applies;
   - **Deliberate difference**: following the repository's existing general components (see [UI standard](ui.md#visual-consistency-and-component-reuse)), or a recorded decision differing from the design; state the basis;
   - **Environment difference**: font rendering, differences between simulator and real device, different test data; state the reason, not counted as a problem;
   - **Conflict with functionality**: the design does not match the requirement, a recorded decision or existing functionality, for example drawing content already decided not to be built or shown, missing an entry or state the requirement asks for, or interaction opposite to the rules. Do not change per the design and do not rule on it yourself; raise it per the next section.

   The share of differing pixels is recorded only for reference, with no uniform pass threshold; even when the share is very low, still check whether the highlighted spots are implementation deviations.
7. **Evidence**: store the design image, implementation screenshot and diff image in the requirement record directory (not in the business repository); the conclusion lists, per page: node, screenshot conditions, masks, difference classification and handling result.

## Design conflicts with functionality

All conflicts found during the comparison must be raised, even if the implementation already follows the requirement correctly. List in the requirement record: page or state, Figma node, what the design draws, what the requirement or decision requires (stating the source or decision ID), the current implementation, and the suggested handling (change the design, change the requirement, or keep as is). Summarize and hand them to the user, who decides whether to inform product or design; do not change functionality per the design before the user decides.

## When a C-end page has no design

Maintain a table in the requirement record, and summarize it to the user before handoff or test submission, so the user decides whether to ask design for a draft:

| Page or state | Entry or route | Change in this work | What the implementation referred to | Points to confirm |
|---|---|---|---|---|
| e.g. Mall empty state | Bottom "Mall" | New | Existing empty-state component, PRD prototype page N | Illustration and copy |

## When it cannot be completed

When Figma access cannot be obtained, or screenshots under equivalent conditions cannot be taken, mark "design comparison incomplete", state which pages are missing and what conditions are lacking, and leave it to the user to decide; do not substitute eyeballing or the conclusion of the UI standard for the comparison.

An incomplete comparison does not pass: the stage-gate evidence `design_check` does not hold, and the change cannot be submitted for testing. Omissions (implementation deviations) must be fixed; deliberate differences and conflicts with functionality go into the improvement proposal table in the UI chapter of the tech design (write "design conflict" or "found during development" as the "source").

## Checking the improvement proposal table

When reviewing, check against the improvement proposal table in the UI chapter of the tech design: every "tentative" item, custom style and page split that appears in the development report, commit message or code comments must have a corresponding entry in the table; those without one are raised as "must-fix" (add them to the table); see "Deviating when the design and contract are not enough" in `references/development-process.md` of the `following-development-process` skill.
