# tapd

Adapter for TAPD, a task platform. A project uses it by setting `delivery.entrypoints.requirements.provider` to `tapd`. All calls go through the TAPD MCP tools; no credentials are kept here.

| Port | What it provides |
| --- | --- |
| [requirements/](requirements/provider.md) | story and task queries, breakdown, task creation and progress for `requirements-management` |
| [intake/](intake/README.md) | the `tapd` intake source for `triaging-intake` |
| [timesheet/](timesheet/README.md) | TAPD timesheet facts and tools for daily sync |
