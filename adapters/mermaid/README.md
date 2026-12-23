# mermaid

Adapter for the read-only workbench page: it renders the `delivery.py status` snapshot as one Markdown page with Mermaid views. Standard library only; nothing is written into host locations.

| Port | What it does |
| --- | --- |
| [`workbench/renderer.py`](workbench/renderer.py) | `render(snapshot) -> str`. The page has "Waiting on me" (open decisions, manual or failed runs, branches ready for acceptance, expired leases, stale quota; each row names the command or link that opens it), then a hierarchy flowchart (parent work item, child work item, run with host, branch; decisions hang on their node), status boards (Mermaid `kanban`, Mermaid 11.4 or later) for runs and work items, and a `gantt` timeline of runs per host and slot with leases. Lists are capped with a "+N more" line, and done work is only counted. Every label is escaped for Mermaid and Markdown. |

Core loads the renderer by path: the one installed `adapters/*/workbench/renderer.py`, or the file named by `LOOME_WORKBENCH_RENDERER`. Run `delivery.py workbench render [--out <path>]` (default `<state-root>/workbench/workbench.md`); it reads the same snapshot as `delivery.py status` and writes only the page. Nothing refreshes it by itself: run the command again, or from your own scheduler.

Host-specific "open this session" links are not here. Each host adapter may provide `workbench/links.py` with `open_with(run) -> [{"label", "command"?, "url"?}]` (see [claude-code](../claude-code/workbench/links.py)); core attaches the answers to the run rows as `open` before rendering.
