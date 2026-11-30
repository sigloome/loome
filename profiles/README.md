# profiles

Profiles: specializations of the core delivery model, for one kind of project (business software, agent harness) or for one role (a product manager). Inheritance is one level only, in the form "base + profile"; a specialization can only be stricter than the base, never looser. The former "bot harness" specialization was dropped because a bot is a channel, a workflow and an environment profile (`core/environments/bot.json`), not a delivery specialization (see [docs/decisions/bot-and-channels.md](../docs/decisions/bot-and-channels.md)).

Put here: rules, extra checks and default config specific to one kind of project or one role. A profile is a directory with a `README.md` (its rules) and a `profile.json`: `description`, `kind` (`project` or `role`), `environment` (the environment profile it runs in, `core/environments/<name>.json`), `rules`, `skills` (`use`, `not_for`), and `env`, an environment-profile fragment (`permissions`, `posture`) that may only add `ask` and `deny` rules and a posture no looser than the host defaults (checked by `dev/tests/test_profiles.py`).

Not here: content common to all projects (goes in `core/`); tool-specific logic (goes in `adapters/`); third-party practices (go in `practices/`).

Current state:

- [product-manager](product-manager/README.md): a product manager who prototypes in the business repos and hands over to engineering (role).
