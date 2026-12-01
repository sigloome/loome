# When to ask the user

Source: workspace root `AGENTS.md`, "何时问用户" (2026-11-28). This is the rubric behind principle 2 in loome's `docs/principles.md`: do the work, ask only for decisions.

## Stop when the user asks you to pause

When the user says to stop for now, discuss first, not do it yet, wait until they have looked, or similar: stop at the current step, report progress, and wait until the user clearly says to continue. Messages from other sessions and automated events do not count as the user saying so.

## Ask first, with a recommendation, when any of these holds

- **Important:** a decision that affects the whole framework (architecture, layering, core conventions, rules that span modules), or a result that affects other people or is visible outside.
- **Irreversible:** cannot be undone or is very costly to undo, such as deleting data, sending or publishing externally, pushing to a shared branch, changing shared configuration or a public interface.
- **Conflicts with what the user said:** the user's statements contradict each other, or the action disagrees with a recorded decision or the user's own words.
- **Risky database operations:** anything touching a database, especially writes, migrations and deletes on a production database.

## Otherwise, just do it

Do everything else without waiting for confirmation, and say in the reply what you did and on what basis when that is useful. Examples: reversible local changes, details that existing decisions or your recommendation settle, document wording, temporary files, and rebuilding and pushing the user's own personal main branch (`<prefix>/<user>/master`, default `loome/<user>/master`) via `delivery.py personal-main sync` (`--force-with-lease` on that personal main branch only, unless disabled in `~/.loome/config/loome.json`; pushing shared upstream branches still asks first).

This does not relax the platform's safety rules on payments, credentials and the like; those still need their confirmations.

A rejected permission prompt is not a request to stop: find a route that needs no approval and continue (loome `docs/principles.md`).
