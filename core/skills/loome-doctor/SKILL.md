---
name: loome-doctor
description: Check that the loome install in use is intact (managed files, host pointers, the ignore rule for the local state directory). Use when the loome install may have been changed or be incomplete, or when the pre-commit check fails.
metadata:
  loome-kind: loome
---

# loome-doctor

When the repo has a repo-level install (`.loome/install-ledger.json` exists), run inside the repo:

```bash
python3 .loome/install/loome.py doctor
```

Otherwise check the user-level install:

```bash
python3 ~/.loome/install/loome.py doctor
```

- Exit code 0: the install is intact.
- Exit code 1: problems, listed one per line (missing, modified or unregistered files; missing or stale pointers; `.loome/local/` not ignored).
- Exit code 2: cannot check (no install ledger, and so on).

Do not edit managed files under the install directory. To change one, change the loome source repo and reinstall.
