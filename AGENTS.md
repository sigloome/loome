# loome development rules

These rules are for changing loome. To use it (install it, set up or recover a loome environment, or set up a loome workspace, that is a project repo, also from an existing workspace), follow [README.md](README.md), "Usage": `python3 install/loome.py init --to <dir> [--from <workspace>]`.

- Read [docs/principles.md](docs/principles.md) (the two core principles; it wins when designs conflict), [README.md](README.md) and [docs/decisions.md](docs/decisions.md) first.
- Change source only. `.loome/` is this repository's self-install result and is git-ignored; to change it, change the source and reinstall, and do not edit it directly.
- Keep no project data, credentials, tokens, cookies or real user data in the repository.
- The core concept layer names no specific tool; tool-specific content lives only in the matching adapter.
- Before adding a directory, type or component, run a classification check: can an existing category hold it, and does its name duplicate an existing category.
- Write new or edited skills and prompts as rubrics: checks with an ID, what passes, when it applies and its level, rather than open-ended prose or fixed counts; existing prose is converted when it is next edited (decisions.md, "2026-11-30 (shared engineering core: the user's answers)").
- Write code comments in English. Write docs and skills in English by default; existing Chinese docs need no dedicated translation, and are converted when they are next edited.
- Where the design is not settled, discuss it in the matching topic file under `docs/decisions/` and record the conclusion before creating directories or writing code.
- When the user makes or changes a decision, write it on the spot into the matching topic file under `docs/decisions/` (with its line in the index, `docs/decisions.md`), label it with `type` (`product`, `technical` or `process`), `scope` (`loome`, `project` or `person`) and `repos` (affected business repos by registry name, if any), and record the user's reply verbatim under that section's "用户原话" (user's own words); when a written-up decision disagrees with the user's own words, the user's words win, and the decision and the affected docs and skills are corrected.
- Pushing: reviewed commits on `main` are pushed automatically (GitHub and the GitLab mirror), never force-pushed; other branches are not pushed.
- **Development workflow.** loome's own changes follow the [development process](core/skills/following-development-process/SKILL.md) and the [review process](core/skills/reviewing-changes/SKILL.md), within the [change-scope rule](core/rules/change-scope.md).
- **Tests.** New or changed main functions come with tests in `dev/tests/`. A loome work item's tests carry its alias and run through the test workflow with `delivery.py --config dev/loome-project.json test … --repo loome`. Tests use a fake `HOME` (and `CODEX_HOME`) and temporary repos, never the real home directory.
- **Before anything merges into `main`:** rebase the branch onto the current `main` and run `sh dev/check.sh` (the full suite); it must print `PASS`, and skipped tests in its count are named in the merge report. An independent review must also have cleared its must-fix items. Only then fast-forward `main` and push. A failing or skipped check means no merge.
