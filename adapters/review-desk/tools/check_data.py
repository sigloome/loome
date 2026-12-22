#!/usr/bin/env python3
"""Check the review data: surfaces, anchor tables and data/specs.json agree.

Checks, per surface anchor table (data/anchors/<surface>.json):
- every anchor has id, page, spec, title; only known fields are used;
- id is a valid data-pid (`<feature>.<area>.<element>`, lower case, dot separated);
- ids are unique within the surface; page is listed in `pages`;
- spec exists in data/specs.json.

Exit code 1 when anything is wrong. Standard library only.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PID_RE = re.compile(r"^[a-z][a-z0-9]*(\.[a-z0-9][a-z0-9-]*){2,}$")
FIELDS = {"id", "page", "state", "spec", "title", "needs", "note"}
REQUIRED = ("id", "page", "spec", "title")


def check(root: Path = ROOT, *, committed_only: bool = False) -> list[str]:
    errors: list[str] = []
    surfaces = json.loads((root / "data" / "surfaces.json").read_text(encoding="utf-8"))["surfaces"]
    local = root / "local" / "specs.json"  # real PRD build, git-ignored
    use_local = (not committed_only) and local.is_file()
    specs_file = local if use_local else root / "data" / "specs.json"
    if not specs_file.is_file():
        return ["data/specs.json missing: run tools/build_specs.py"]
    specs = json.loads(specs_file.read_text(encoding="utf-8"))["specs"]
    seen_ids = set()
    for s in surfaces:
        sid = s["id"]
        if sid in seen_ids:
            errors.append(f"surfaces.json: duplicate surface id {sid}")
        seen_ids.add(sid)
        local_anchor = root / "local" / "anchors" / f"{sid}.json"
        path = local_anchor if (use_local and local_anchor.is_file()) else root / "data" / "anchors" / f"{sid}.json"
        if not path.is_file():
            errors.append(f"{path.relative_to(root)}: missing")
            continue
        table = json.loads(path.read_text(encoding="utf-8"))
        pages = table.get("pages", {})
        pids = set()
        for i, a in enumerate(table.get("anchors", [])):
            where = f"{path.relative_to(root)}[{i}]"
            for k in REQUIRED:
                if not a.get(k):
                    errors.append(f"{where}: missing '{k}'")
            extra = set(a) - FIELDS
            if extra:
                errors.append(f"{where}: unknown fields {sorted(extra)} (no CSS selectors here)")
            pid = a.get("id", "")
            if pid and not PID_RE.match(pid):
                errors.append(f"{where}: id '{pid}' is not a valid data-pid")
            if pid in pids:
                errors.append(f"{where}: duplicate id '{pid}'")
            pids.add(pid)
            if a.get("page") and a["page"] not in pages:
                errors.append(f"{where}: page '{a['page']}' not in pages")
            if a.get("spec") and a["spec"] not in specs:
                errors.append(f"{where}: spec '{a['spec']}' not in data/specs.json")
    return errors


def main() -> int:
    committed_only = "--committed" in sys.argv[1:]
    errors = check(committed_only=committed_only)
    for e in errors:
        print(f"check_data: {e}", file=sys.stderr)
    if not errors:
        print("check_data: ok")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
