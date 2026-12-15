# dingtalk

Adapter for DingTalk: chats as an intake channel, and DingTalk docs as the place reviewed documents are published.

| Port | What it does |
| --- | --- |
| [`intake/`](intake/README.md) | DingTalk chats as an intake channel for `triaging-intake` (`source` `chat`) |
| [`docs-sync/`](docs-sync/README.md) | publishing reviewed repo Markdown as DingTalk docs with the `dws` CLI, UI import as fallback |
| [`channel/`](channel/README.md) | DingTalk channel port (`core/channel/`): inbound envelope parsing and outbound `/humanizer-zh` -> sanitize chain |
| [`handoff/`](handoff/README.md) | DingTalk outbound handoff sender (`core/handoff/`): G1-G4 confirmed `dws` group/DM delivery |

## Meeting summaries

The [manifest](plugin.json) declares `bot-meeting`. Its [hooks](meeting/plugin.py) contribute a structured route option, check authorization, prepare material and turn the tool-free model result into a card draft and optional same-group reminder. The host supplies the project layer (`plugins.enabled`), conversation policy, inference, state and outbound cleaning through the workflow context. Disabled by default. Local transcription needs PyAV, NumPy, sherpa-onnx and SenseVoice files under the bot state directory. The plugin never sends a message itself.

Skills: per decisions.md "2026-11-28 (skill placement: weekly report, Figma, DingTalk, humanizer)", `reading-dingtalk-chats` belongs in this adapter, and `manage-dingtalk-bot` and `grant-dingtalk-bot-access` belong in the bot environment profile. They are not added here yet: the intake and docs-sync guides say what to do without `reading-dingtalk-chats`. Trigger to port it: the first loome-only environment (no workspace skills) that reads DingTalk chats.
