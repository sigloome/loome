# Core principles

These two principles are the basic idea of loome. Every design choice is checked against them; when a proposal conflicts with one, the principle wins unless the user decides otherwise. Recorded 2026-11-28 (see [decisions.md](decisions.md), "2026-11-28 (core principles)").

## 1. Runs anywhere, configured once

loome runs the same way wherever work happens: on the user's machine, in cloud agent sessions, as the bot, and on colleagues' computers.

- Configuration is easy to share and portable. Everything loome needs is stored so it can be reproduced in another environment, split by owner (loome, project, person, machine) so each environment picks up only what it should.
- Setting up a new environment is automatic: choose the project, restore, and get the same behaviour.
- Secrets stay personal and machine-local; they are injected at run time, never copied into shared config.

## 2. Does the work; asks only for decisions

loome should get things done on its own and keep human-in-the-loop time as low as possible.

- Whatever the agent can handle, it handles automatically and keeps going, even when the problem is hard.
- It comes to a human only when it meets something that needs the human's decision. The cases are listed in [core/rules/asking-the-user.md](../core/rules/asking-the-user.md) (ported from the workspace `AGENTS.md` "何时问用户" rule): the user asked to pause; the decision is important (including anything framework-wide) or irreversible; it conflicts with what the user said before; or it is a risky database operation.
- Anything else it decides by the recorded decisions or its own recommendation, does it, and reports what it did when that is useful.
- A rejected permission prompt is not a request to stop: find a way that needs no approval and continue. This holds for read-only or reversible local effects; a denied shared, outbound, irreversible, credential or permission effect, or a user's "deny", is a gate: do not route around it (`HITL-6`, `HITL-7` in `core/rules/asking-the-user.md`).
