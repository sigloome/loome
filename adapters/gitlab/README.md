# gitlab

Generic GitLab adapter (works with any GitLab MCP server, including ExternalSuite GitLab). All calls go through the configured GitLab MCP tools; intake is read-only and no credentials are stored here.

| Port | What it provides |
| --- | --- |
| [intake/](intake/README.md) | the `gitlab` intake source for `triaging-intake` (auto-attaches completion callback) |
| [callback/](callback/README.md) | human-gated completion comment + status/assignee check and confirmed delivery |
