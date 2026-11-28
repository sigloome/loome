# core/formats

Host formats that several tools share, one subdirectory per format, such as the `.agents/skills` directory convention or Claude-style hook JSON.

Put here: the format's description and the pointer declarations that write host locations in that format (`pointers.json`, see [install/README.md](../../install/README.md)).

Not here: formats only one tool uses (they go in that tool's adapter); tool-specific code that reads or writes the format.

Formats:
- `agents-skills/`: every skill as a symlink in `.agents/skills/<name>`.
- `agents-md/`: the optional `<!-- loome -->` block in a repo's `AGENTS.md` (see [agents-md/README.md](agents-md/README.md)).
- `hooks-json/`: Claude-style hook JSON (shared by Claude Code's settings.json and Codex's hooks.json).
