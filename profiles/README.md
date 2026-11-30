# profiles

Profiles: specializations of the core delivery model (business software, agent harness). Inheritance is one level only, in the form "base + profile"; a specialization can only be stricter than the base, never looser. The former "bot harness" specialization was dropped because a bot is a channel, a workflow and an environment profile (`core/environments/bot.json`), not a delivery specialization (see [docs/decisions/bot-and-channels.md](../docs/decisions/bot-and-channels.md)).

Put here: rules, extra checks and default config specific to one kind of project.

Not here: content common to all projects (goes in `core/`); tool-specific logic (goes in `adapters/`); third-party practices (go in `practices/`).

Current state: no profiles yet.
