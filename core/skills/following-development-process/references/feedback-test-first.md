# Feedback becomes a test first

Part of [the development process skill](../SKILL.md).


Applies to user feedback in any project, in chat, from the bot, or as the user's comments in reviews. Red/green mechanics are `TD-4`/`TD-5` in ``<loome>/core/delivery-workflow/docs/test-rubric.md``; formal bug items follow `bug-workflow.md` and `FB-2` (register with `--derived-from <IT alias>`).

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| `FB-1` | Feedback that reports a defect or expected behaviour a test can assert gets a reproducing test, in the repo's own test framework, written and run red before any code change; after the fix it runs green and stays as a regression test | Feedback reporting a defect or expected behaviour | Must-fix |
| `FB-2` | The test names its source (the bug alias, else the gist of the user's words) and is registered with `delivery.py checks add --kind test --title … --statement … --derived-from <source> --impl <test file::name> --oracle-evidence <TR-… of the recorded red run (`test run … --expect fail`)>`, so the feedback chain tracks it. `--derived-from` takes a bug, decision or AC record, never an intake or note. Chat feedback with none: record the user's words first with `loome.py decisions record --ledger-id <id> --type … --scope loome\|project --title … --decision …` (scope never `person`, which `checks add` rejects), and the statement quotes them. Bot feedback (bot sessions are not captured, so `decisions record` can't take it): it goes through intake to a bug item (`bug-workflow.md`), and the check is derived from that bug alias (`IT-…`) once it exists | An `FB-1` test exists | Must-fix |
| `FB-3` | Feedback no test can assert (visual judgement, external system) is said so explicitly, and verified another way: a one-off criterion is marked `manual` in the coverage table (`TD-1`) and recorded with `test record --env …`; a standing project-level check is a `--kind rubric` check. Never skipped silently | Feedback `FB-1` cannot cover | Must-fix |
