# Profile: product manager

A role profile for a product manager who builds annotated, runnable prototypes directly in a project's real business repos, records the product decisions and acceptance cases, and hands the prototype to engineering. The flow is [core/delivery-workflow/docs/prototype-flow.md](../../core/delivery-workflow/docs/prototype-flow.md); this profile is how the product manager's agent works inside it. Decided in the PM demo work (Q11, Q23: "yes"; Q26: "prototype and engineer branch should be seperate").

It is "base + profile": everything in `core/` applies, and this only adds rules and asks for more; it loosens nothing.

## Applying it

The product manager runs loome as the `colleague` environment on their own machine (`python3 install/loome.py init … --env colleague`, see the `setting-up-loome` skill). `core/environments/colleague.json` stays as it is: it adds no permission rules and loosens no posture. The profile's `env` object (in [profile.json](profile.json)) goes into the product manager's own env repo as `environments/colleague.json` (merge it with what is there), and `loome restore --env colleague` applies it: its `ask` rules are added and its posture is taken key by key, which restore allows only when it is not looser than the host defaults.

The project points its product managers at this README from its own rules (`paths.project_rules` or `.loome/config/rules.md`), so the rules reach their sessions; a project-owned PM skill (for the review page and its annotations) lives in the project, not here.

## Skills

- Use: `triaging-intake` (requests coming in and deferred work items in `intake` status), `requirements-management` (the work item, its acceptance cases and decisions), `reviewing-changes` (self-check of the prototype's UI changes), `checking-mcp-servers`, `setting-up-loome`, `loome-doctor`.
- Not for this role: `development-workflow` and `following-development-process` (engineering phases after the handoff; the engineer's agent runs them).

## Permission posture

- Permission mode `ask` and the sandbox on, the same as the host defaults; network access is left to the host default, since a prototype runs against the real development backend.
- No `allow` rules beyond loome's defaults. Record writes (`delivery.py data add/update/link`) ask, as in every environment but `local`.
- `git merge`, `git rebase`, `git cherry-pick`, `git pull` and renaming branches ask: a prototype branch is never merged into an engineering branch, so anything that combines branches is the person's call. Pushes already ask in loome's defaults.

## Rules

| ID | Passes when | When | Level |
| --- | --- | --- | --- |
| PM-01 | every commit is on a `proto/<name>` branch; nothing is committed to, merged into or rebased onto an engineering branch (feature, integration, release, main) | editing a business repo | must |
| PM-02 | the business repo's own rules file (its `AGENTS.md` or equivalent) was read before the first edit in it | editing a business repo | must |
| PM-03 | every product rule the prototype shows is a `type: product`, `stage: prototype` decision or an acceptance case on the iteration; every technical-only choice is a `type: technical`, `stage: prototype` decision left `proposed` (see PM-10) | while prototyping | must |
| PM-04 | the agent never marks a product decision `decided` on its own: it records the question and its recommendation as `proposed` and the product manager decides, with `decided_by` and their words in `user_words` | recording decisions | must |
| PM-05 | dev servers start through `delivery.py ports run` (a singleton after taking its lease), or after a `ports preflight` that passed, and a running singleton is reused, not started again ([ports.md](../../core/delivery-workflow/docs/ports.md), PT-01 to PT-04) | starting a dev server | must |
| PM-06 | a change that only makes the prototype run or show (skipping login, mock data, review markers) takes effect only in local development and is refused on the development server and in production; it stays on the prototype branch unless the project decided to keep that kind | adding such a change | must |
| PM-07 | no push, merge request, deployment or message to others without the person's go-ahead in the session | anything outward-facing | must |
| PM-08 | dependency versions, build tooling and CI of a business repo are unchanged; where the prototype would need such a change, it is recorded as a `type: technical` decision and the person is asked before changing shared tooling | while prototyping | should |
| PM-09 | engineering takes over only through the handoff: `gate advance <work-item> --phase selected`, which passed | handing off | must |
| PM-10 | no pure technical decision comes up to the product manager during prototyping: when a meaningful technical-only problem arises (no effect on product rules), the agent automatically surveys candidates, chooses one switchable provisional solution, and records it as `type: technical`, `stage: prototype`, `status: proposed` with `chosen`, `candidates` (the other candidates and their comparisons) and switchability notes, leaving engineering free to switch after handoff | while prototyping | must |
| PM-11 | every handoff summary and "copy to AI" spec includes a two-column Change Attribution List (`Requested` / `Self-added`), explicitly writing `None` when a column is empty | handing off or exporting a spec | must |
| PM-12 | zero open product TBDs remain before handoff: no linked `type: product` decision is `proposed` and no unresolved product TBD remains in the handoff spec or review shell | before handoff (`prototype` → `selected`) | must |
| PM-13 | UI restraint: never add explanatory micro-copy, review hints, or demo badges inside the real product UI itself; keep all review annotations in the external review shell or handoff list | editing prototype UI | must |
| PM-14 | tiered correction distillation: before updating skills or rules from feedback, classify each correction as (a) a one-off requirement change, (b) a scenario rule, or (c) a standing preference; persist only (b) or (c) at its matching scope | distilling feedback into rules or skills | must |
