# agents-skills

Convention: the host reads skills from `.agents/skills/<name>/SKILL.md`. At install time, each skill in the install directory gets a relative symlink under `.agents/skills/`: user-level installs put it in `~/.agents/skills/`, repo-level installs in `<repo>/.agents/skills/`. Symlinks are not recorded in the ledger; they are recognized by "the target is inside the install directory".

A skill's frontmatter `name` must equal the directory name (the symlink name): Codex matches by link name, and the install fails on a mismatch.
