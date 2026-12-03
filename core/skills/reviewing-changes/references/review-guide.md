# Weekly project review guide

A scheduled run (weekly to start; the host schedule is set up outside loome) regenerates the project's concise review guide, which reviews read through `paths.review_guide` (default `.loome/config/review-guide.md`).

Thresholds below (3 occurrences, 60 lines) are tunable defaults; a project may change them in its guide header.

Inputs: active `rubric` checks (`delivery.py checks select`/`q --kind check`), recent review findings (`*findings.jsonl`), recurring feedback groups (`feedback reconcile`), and the project rules (`paths.project_rules`).

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| RG-1 | Every line of the guide is a pattern seen at least 3 times in the inputs' window, or comes from an active rubric check; no other line | Run | Must-fix |
| RG-2 | Each line cites its source ids (check alias, finding id, feedback group fingerprint); a line with no id is removed | Run | Must-fix |
| RG-3 | The guide holds no secrets, tokens, personal data or raw transcript text, only short paraphrased rules | Run | Must-fix |
| RG-4 | The guide is at most 60 lines; when over, the lowest-count lines go first and active-check lines stay | Run | Must-fix |
| RG-5 | The run states, for the owner, what changed against the previous version (added, removed, reworded lines, with ids) in a few lines; an unchanged guide is reported as unchanged and not rewritten | Run | Must-fix |
| RG-6 | The change is committed through the project config commit command (`loome.py config commit`, being added separately), never with plain `git push`; if that command is unavailable, the run leaves the file uncommitted and says so | Run | Must-fix |
| RG-7 | Lines that restate project rules are replaced by a pointer to the rule, not copied | Run | Suggestion |
