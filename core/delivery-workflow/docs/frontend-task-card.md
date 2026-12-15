# Front-end task card

For a requirement with pages, each front-end task in the development plan gets one card. The `planned` gate checks them (`ui_basis.task_cards`): on a card with `frontend: true`, `ui_section`, `design_ref` and `acceptance` are required, and the acceptance must contain "compare against" (or "对照"). The rules behind it are in the [UI chapter of the technical design convention](tech-design-doc.md#ui-chapter).

| Field | Evidence key | Required | How to write it |
|---|---|---|---|
| Task | `task` | yes | task ID or name |
| Front-end task | `frontend` | yes | `true` |
| UI chapter node | `ui_section` | yes | link to the design doc's UI chapter (node or section anchor) |
| Design or PRD node | `design_ref` | yes | design file and node, or PRD section / demo page; without a design file, the PRD basis |
| Acceptance | `acceptance` | yes | "compare against <UI chapter node / design node>", then the concrete checks, including usable-state and dependent API targets from the [speed matrix](speed-rubric.md) |
| Writable files, dependencies, contract location | — | per the parallel development convention | see the project's multi-worktree parallel development rules |

In the evidence file (the iteration's `gate-evidence.json`; location in [stages.md](stages.md)):

```json
{"ui_basis": {"status": "passed", "evidence": "UI chapter t14#ui",
  "pages": {"Product settings": "PRD SC-02"},
  "task_cards": [{"task": "F1", "frontend": true, "ui_section": "tech-design/t14.md#ui",
                  "design_ref": "PRD SC-02", "acceptance": "Compare against the t14 UI chapter structure list: tabs in the drawer and preview position"}]}}
```
