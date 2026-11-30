# Design proposals

Architecture-level proposals that await the user's decision. A proposal here is not a decision: nothing in it is built until the user answers its questions and the answers are recorded in [../decisions/](../decisions/) with the user's words (see AGENTS.md). Once decided, the proposal is marked with the decision's section title, or removed when the decision text replaces it.

| Proposal | Date | Status |
| --- | --- | --- |
| [shared-engineering-core.md](shared-engineering-core.md): one verification loop (intake, repro, regression case, selection, staged runs, review gate, flakes) for business code and the harness, with a command runner and a bench runner as adapters | 2026-11-30 | decided: decisions.md, "2026-11-30 (shared engineering core: the user's answers)"; not built |
| [automatic-feedback-chain.md](automatic-feedback-chain.md): signals → intake → decisions → checks → review → local merge check → regression watch, opt-in per stage with modes, versioned presets and stage contracts; the `check` record; triggers, hosts (Claude Code, Codex, Antigravity), privacy, feedback issues | 2026-11-30 | decided: decisions.md, "2026-11-30 (automatic feedback chain: opt-in per stage)" and "… the open design questions"; not built (to be built in Antigravity desktop) |
| [test-selection-rubric.md](test-selection-rubric.md): which tests a change adds (TA) and which cases a run includes (SEL), replacing the random sample | 2026-11-30 | decided in principle (Q3 of the same decision); thresholds to tune after a trial run |
