# TAPD requirements provider

Read this when the project's `delivery.entrypoints.requirements.provider` is `tapd`. It implements the `requirements/` port for [`requirements-management`](../../../core/skills/requirements-management/SKILL.md); the generic rules are in [interaction-protocol.md](../../../core/delivery-workflow/docs/interaction-protocol.md).

## Defaults

- The default workspace (project ID and name) and owner come from the project doc named by `paths.requirements_provider_rules` in `.loome/config/project.json`, and the person from the current session. A value the user gives this time wins and doesn't change the defaults.
- With no default and nothing specified, find it or ask. Never infer a person from the OS user name, a token or a record's creator.
- A named project without an ID: call `get_user_participant_projects`, drop `category=organization`, and ask only if several match.
- This provider does not hand its identities to other systems.

## Query scope

- A full project list has no owner filter. Filter by owner only for "my …" or a named owner.
- "My requirements": `entity_type=stories`. "My tasks": `entity_type=tasks`. Stories and tasks are different objects.
- "My open work", "my todo" or an unspecific "what's left": query stories and tasks separately and count them separately. If the conversation is clearly continuing a story list, keep querying stories and say which object type it is.
- "My" means `owner`, not creator or developer. Keep shared records. When checking results, split `owner` on its real separator (usually `;`) and match the whole name, never a substring.
- If it is unclear whether the API owner filter matches multi-owner fields, check the current official API doc. If still unclear, fetch all pages in the same project and status/iteration scope without the owner filter and filter locally, or say plainly that shared records may be missing. Don't guess wildcard syntax.

## Query steps

1. Check the tool declarations and use the real parameters. Core tools: `get_stories_or_tasks`, `get_story_or_task_count`. Names may carry a host prefix such as `mcp__mcp-server-tapd__`. On auth failure or a missing tool, report the block; never report it as zero results, and never read or show a token.
2. For stories, call `get_workflows_status_map` and `get_workflows_last_steps` with `system=story` to get the real status aliases and end states. If a story category ID is needed, get it from `get_workitem_types` and read each workflow; never invent category IDs. If categories have different rules, filter and dedupe by category.
3. Stories: exclude workflow end states and states that clearly mean rejected, terminated or cancelled. Keep planning, scheduled, in development, submitted for test, testing, awaiting release, on hold and other unfinished states.
   - A "released, awaiting regression" state counts as unfinished and is counted apart from "not yet released", unless the project configures it as an end node; the real end states win, and say how the counting differs.
   - Exclude it only when the user asks for "not yet released".
   - Project-specific status IDs stay in the project doc.
   - Tasks use the declared `open` and `progressing`, excluding `done`. Never apply story statuses to tasks.
4. Personal query: `owner=<confirmed owner>`; full project query: no owner. Set the chosen status, iteration and other filters, the same for list and count.
   - Pass `limit` and `page` explicitly; sort by `modified desc` by default.
   - Request only the needed fields, such as `id,name,status,owner,due,modified,iteration_id`. Lists don't need descriptions.
   - Breakdown or execution must request `description` and read related comments, attachments and child stories.
   - Read custom field config before using custom fields.
5. Check paging against the count or list total. Fetch small sets whole; when the user asks for everything, page through and dedupe by ID. A large list may show the most recent N, stating the total matched, shown and not shown. If filters disagree with returned status or owner, don't trust the total: fetch all relevant pages and check locally, or state the limit. If workflow metadata fails, say the completion rule can't be confirmed; never guess a status map.

## Output

- Start with project, owner, object type and total matched.
- Table: title (clickable link), status in the workflow's display language, due date ("not set" if empty); add owner when shared.
- Links: prefer the tool's `url_template`. Verified fallback for stories: `https://www.tapd.cn/{workspace_id}/prong/stories/view/{id}`. Tasks use the template actually returned; never reuse the story path.
- With "released, awaiting regression" records, give that count and the "not yet released" count separately. Compute a full distribution only from complete results or same-scope counts.
- Keep parent and child stories; don't drop parents, and don't call the item count independent development effort. Zero results: say there are no open records in scope.
- Queries are read-only. Breakdown and task creation, handling a requirement, or finishing a task allow the task creation and progress updates in that scope. Analysis or planning alone writes nothing. Installing the skill authorises no change to any live requirement.
- Don't store an old result as the current answer; live data changes.

## Breakdown and task creation

1. Pin the story ID. Read the full description, acceptance, parent/child links, comments and attachments. Read linked design or code-hosting links as needed. Report inaccessible links or content; never invent requirements. Ask only when a missing piece affects scope or data correctness; decide routine implementation choices yourself.
2. Query the story's existing tasks, including done ones, with the `story_id` filter, and verify the returned link. If the tool lacks that filter, use what the API supports and verify; a similar title is never a link. On reruns, reuse tasks that still fit and add only new scope. After a timeout, an unclear result or partial success, query again before continuing so nothing is created twice.
3. Split by independently verifiable deliverables: one task for a simple story; more for different modules, clients, dependencies or verification targets. Each description: goal, scope and non-goals, the story acceptance it covers, modules touched, how it is verified, dependencies. Map every acceptance item to a task. No fixed "front end / back end / test" trio, no empty tasks.
4. Tell the user the breakdown briefly, then create within the authorised scope without asking again.
   - Call `create_story_or_task` with `workspace_id` from the story, `options.entity_type="tasks"`, `options.story_id=<story ID>`, `options.owner=<confirmed owner>`, a title and a description.
   - **`story_id` links a task to its story. `parent_id` is the parent-story relation and never replaces `story_id`.**
   - Don't reassign existing tasks to yourself. Others' tasks are references and dependencies only; don't act on or update them without explicit permission.
   - New tasks go to the current user unless the user names another split.
5. Set iteration, planned dates or priority only when needed and grounded; never invent schedules, effort or owners. After creating, read the returned ID and link and check story link, owner and initial status (expected `open`). If the status differs, report it and fix it the supported way; never create again because of it. Return the task list with a suggested order, keeping successes and failure reasons.

Call shape of the connected tool (recheck the declaration at run time; use real values):

```javascript
create_story_or_task({
  workspace_id: "<workspace ID>",
  name: "<specific, acceptable task title>",
  options: {entity_type: "tasks", story_id: "<story ID>", owner: "<confirmed owner>", description: "<goal, scope, acceptance, verification, dependencies>"}
})
```

## Task-level development

- To handle a story, first link tasks as above; reuse fitting tasks. If task creation fails on permissions or the tool, report the block and keep the breakdown; don't claim tasks exist. Wait for a fix, or for the user to allow local-only task records, before implementing.
- For each task, read status, description and dependencies; find the code repo and local checkout and follow its `AGENTS.md` and dev/test rules. Ask for the location only when real links can't settle it. Work in dependency order and reuse verified code and test evidence.
- When implementation actually starts and is authorised, call `update_story_or_task` with `entity_type="tasks"`, the task `id`, `status="progressing"`. Development, tests and regression follow the task's acceptance; reuse existing dev/debug skills without extra design approval rounds.
- Report task ID/link, story, changed locations, verification, gaps and blocks. Record task IDs, branch, MR and next step so "continue" can resume; check the live task and code again rather than trusting old records. No credentials in records.
- Set `done` only when every acceptance item is met with real verification. If acceptance requires merge, deploy or human acceptance, wait for it; otherwise say "code done", "awaiting merge", "awaiting test" and keep it in progress. Failing or unrun tests never allow `done`.
- When all tasks are done, summarise acceptance coverage and remaining release and regression items. Task done is not story closed or released. Before changing story status, read the workflow's legal transitions and meet the target state's real conditions. Pushing tasks forward does not authorise merging, deploying, closing the story, editing others' tasks or sending notifications.

## Records in loome

| TAPD | loome |
| --- | --- |
| story | the iteration's `external_refs` entry `tapd:<workspace_id>:story:<id>` |
| task | a `task` record (`parent` = the iteration) with `external_refs` entry `tapd:<workspace_id>:task:<id>` |

- Iterations imported with `loome data import --from iteration-record` may carry `tapd_story` instead of an `external_refs` entry.
- Find an iteration by story ID with `delivery.py data get <story id>` (resolves a `legacy` value). `q --text` matches only titles and bodies, not `external_refs`; when the story ID isn't a legacy value, list iterations and match `external_refs` or `tapd_story`.
- Before creating a TAPD task, check for a `task` record with the same reference; after creating one, add or update the record (`--op-id` for the add, `--expect-rev` for the update) and read back both sides.

## Call patterns

| User says | Do |
| --- | --- |
| "What requirements do I still have open?" | personal open stories in the default workspace only |
| "Break this requirement down and create tasks" | read the story and existing tasks, create the missing linked tasks, return links; don't start development |
| "Handle this requirement" | break down into linked tasks, then develop and verify each, updating progress on evidence |
| "How should this be split?" | the breakdown plan only |
| "Continue this task" | restore the task's live status, code and verification progress |
