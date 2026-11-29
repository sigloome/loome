"""status: what an agent needs to know about the install in use, in one read-only command.

    loome.py status [--user | --repo ROOT]

Agents used to explore the install with shell listings (`ls ~/.loome`, `cat
local/environment.json`, `--help` of each command), and every such compound
line asked for permission. This prints the same facts and the exact commands
to copy, so one allowed command answers it. It reads files only.
"""

from __future__ import annotations

import json

from . import extensions, ledger
from .common import LOCAL_NAME, LoomeError, Scope, resolve_state_root

CLONES = "restored-clones.json"


def _clones(scope: Scope) -> list[str]:
    try:
        return list(json.loads((scope.root / LOCAL_NAME / CLONES).read_text(encoding="utf-8"))["clones"])
    except (OSError, ValueError, KeyError, TypeError):
        return []


def run(scope: Scope, out) -> int:
    ref = scope.ref
    launcher = f"python3 {ref}/install/loome.py"
    print(f"loome status: {scope.label()}", file=out)
    try:
        led = ledger.load(scope)
    except LoomeError:
        led = None
    if led is None:
        print("installed: no (run `install` from a loome source checkout)", file=out)
    else:
        src = led.get("source") or {}
        commit = (src.get("commit") or "unknown")[:12]
        print(f"installed: yes, from source commit {commit}"
              + (" (with local changes)" if src.get("dirty") else ""), file=out)
    root, origin = resolve_state_root(scope)
    print(f"state root: {root} ({origin})", file=out)
    if scope.kind == "user":
        env = extensions.environment(scope.root)
        if env:
            ext = (env.get("extensions") or {}).get("person", True)
            posture = ", ".join(f"{k}={v}" for k, v in sorted((env.get("posture") or {}).items()))
            print(f"environment: {env.get('env')} (person extensions: {ext}"
                  + (f"; posture: {posture}" if posture else "") + ")", file=out)
            if env.get("person_dir"):
                print(f"person layer: {env['person_dir']} -> {scope.root / 'user'}", file=out)
        else:
            print("environment: none restored yet", file=out)
        clones = _clones(scope)
        print("restored clones: " + (", ".join(clones) if clones else "none"), file=out)
    print("commands (run each alone, exactly as shown; they print their own result):", file=out)
    rows = [
        ("check this install", f"{launcher} doctor"),
        ("this summary", f"{launcher} status"),
        ("all commands and options", f"{launcher} --help"),
        ("what an install would change", f"{launcher} install --dry-run"),
        ("rebuild an environment (writes)", f"{launcher} restore --env local|cloud|bot|colleague "
                                            "[--person DIR] [--repo CLONE]"),
        ("retention of a clone", f"{launcher} retention check --repo CLONE"),
        ("the project data store", f"python3 -B {ref}/core/delivery-workflow/delivery.py data q --kind KIND"),
    ]
    for what, cmd in rows:
        print(f"  {what}: {cmd}", file=out)
    print(f"docs: read {ref}/install/README.md and {ref}/core/router.md with your file-reading tool",
          file=out)
    return 0

