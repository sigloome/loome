# hooks-json

Claude-style hook JSON, used by both Claude Code (`hooks` in `settings.json`) and Codex (`hooks` in `hooks.json`):

```json
{"hooks": {"<host-event>": [{"matcher": "<regex, optional>", "hooks": [{"type": "command", "command": "…", "timeout": 10}]}]}}
```

loome writes one group (one handler) per hook, at the end of the list, and recognizes it by whether its `command` points into the install directory. The host is declared in each adapter's `pointers.json` (`hook-host`), which also holds the mapping from generic events to host event names.

This directory holds only this description and no pointer declaration: which file the format lands in and which events are available is up to the adapter.
