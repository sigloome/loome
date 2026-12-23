# core

The general delivery model: everything independent of specific tools and project types.

Put here:
- [router.md](router.md): what agents read first, with the always-on rules in short form and the skill table.
- `rules/`: the always-on working rules in full (when to ask, change scope, delegation, shell commands, artifact placement). See [rules/README.md](rules/README.md).
- General skills (`skills/<name>/SKILL.md`), contracts, port definitions, and port-level common logic (access control, confirming external writes, and so on).
- `formats/`: host formats several tools share.
- `hooks/`: the built-in agent hooks (session rules, commit check, delete guard, doc size, decision capture), each declared once and registered by the host adapters. See [hooks/README.md](hooks/README.md).
- `decisions/`: the batched decision-capture ledger, review bundle builder, deterministic verbatim recorder and batch labeler (`loome decisions`). See [decisions/README.md](decisions/README.md).
- `environments/`: environment profiles (local, cloud, bot, colleague) that `loome restore --env` reads.
- `permissions.json`: loome's default permission policy (which commands run without asking, which ask, which are refused), rendered by each host adapter. It names commands, not agent hosts or services. See "Permission policy" in [install/README.md](../install/README.md).
- `delivery-workflow/`: the generic delivery workflow (unified `work_item` tree with private `feedback` sidecars, phases and gates) behind the `triaging-intake`, `requirements-management` and `development-workflow` skills. See [delivery-workflow/README.md](delivery-workflow/README.md).
- `channel/`: messaging channel port and outbound pipeline (`polish` -> `sanitize`). See [channel/README.md](channel/README.md).
- `runner/`: headless agent runner port (`RunnerRequest`, `RunnerResult`, `HeadlessRunner`). See [runner/README.md](runner/README.md).
- `orchestration/`: host-neutral orchestration executor port (`WorkerSpec`, `WorkerHandle`, `WorkerStatus`, `OrchestrationExecutor`). See [orchestration/README.md](orchestration/README.md).
- `connectors/`: outside-sandbox connector proxy port (project `connectors.json`, secret resolution, read-only tool filtering). See [connectors/README.md](connectors/README.md).
- `workflow/`: channel-driven request workflow (`receive` -> `authorize` -> `route` -> `prepare` -> `run` -> `polish` -> `sanitize` -> `send` -> `record`) and local SQLite `RunStore`. See [workflow/README.md](workflow/README.md).
- `handoff/`: channel-agnostic outbound handoff drafts, G1–G4 safety gates (trust-zone redaction, allowlist, SHA-256 + `--confirm`, idempotent receipts), and typed HITL routing (`clarification`, `triage_decision`, `code_review`, `permission_admin`, `outbound_confirm`, `acceptance_release`). See [handoff/README.md](handoff/README.md).

Not here:
- Any specific tool name or tool-specific logic (goes in `adapters/<tool>/`, including skills that only work on one host: `adapters/<tool>/skills/`).
- Rules that apply only to one kind of project (`profiles/`), or to one project (that project's own rules doc, `paths.project_rules`).
- Third-party practices (`practices/`).
- Install, upgrade and doctor code (`install/`).
