# dingtalk

Adapter for DingTalk: chats as an intake channel, and DingTalk docs as the place reviewed documents are published.

| Port | What it does |
| --- | --- |
| [`intake/`](intake/README.md) | DingTalk chats as an intake channel for `triaging-intake` (`source` `chat`) |
| [`docs-sync/`](docs-sync/README.md) | publishing reviewed repo Markdown as DingTalk docs with the `dws` CLI, UI import as fallback |
| [`channel/`](channel/README.md) | DingTalk channel port (`core/channel/`): inbound envelope parsing and outbound `/humanizer-zh` -> sanitize chain |
| [`handoff/`](handoff/README.md) | DingTalk outbound handoff sender (`core/handoff/`): G1-G4 confirmed `dws` group/DM delivery |

Skills: per decisions.md "2026-11-28 (skill placement: weekly report, Figma, DingTalk, humanizer)", `reading-dingtalk-chats` belongs in this adapter, and `manage-dingtalk-bot` and `grant-dingtalk-bot-access` belong in the bot environment profile. They are not added here yet: the intake and docs-sync guides say what to do without `reading-dingtalk-chats`. Trigger to port it: the first loome-only environment (no workspace skills) that reads DingTalk chats.
