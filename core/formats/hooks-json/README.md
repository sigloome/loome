# hooks-json

Claude 式 hook JSON，Claude Code（`settings.json` 的 `hooks`）和 Codex（`hooks.json` 的 `hooks`）都用：

```json
{"hooks": {"<宿主事件>": [{"matcher": "<正则，可省>", "hooks": [{"type": "command", "command": "…", "timeout": 10}]}]}}
```

loome 每个 hook 写一个组（一个 handler），放在列表末尾，按 `command` 是否指向安装目录识别。宿主写在各自适配器的 `pointers.json`（`hook-host`），通用事件到宿主事件名的映射也在那里。

本目录只有说明，没有指针声明：同一格式落在哪个文件、哪些事件可用，由适配器决定。
