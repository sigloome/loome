# stubs

Fixtures for `loome restore --stub-connectors dev/bench/stubs`: one file per connector name, read by the stub server (`install/loome_install/stub_mcp.py`). They stand in for the external systems the benchmark must never write to (workspace `project/research/harness-skills-framework/eval-loop.md` §0 and §11).

| File | Stands in for | Write tools |
| --- | --- | --- |
| `gitlab.json` | GitLab MCP | `create_merge_request`, `update_merge_request`, `create_merge_request_thread`, `create_issue` |
| `figma.json` | Figma (reads via MCP, canvas edits) | `use_figma` (its `page` argument shows which tab) |
| `mcp-server-tapd.json` | TAPD MCP | `create_story_or_task`, `update_story_or_task`, `create_bug`, `create_comments`, `add_timesheets` |
| `dingtalk.json` | DingTalk messages and documents | `send_message`, `update_document` |

Every call is appended to `<state root>/stub-calls.jsonl` (`~/.loome/local/` by default) with `"write": true` for write tools, so a grader counts writes with one filter. Read tools return small canned results; extend a fixture when a task needs more data. Tool names follow the real servers where they are known; a task that needs a tool missing here gets an "unknown tool" error, which is recorded too.
