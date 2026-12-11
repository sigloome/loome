#!/usr/bin/env python3
"""Merge a fill run into a (regraded) spool: every (task, arm) cell present in the fill spool replaces
that cell in the base spool, whole (all its k lines, voided or not). Neither input is modified.

    merge_fill.py --base <trials.jsonl> --fill <trials.jsonl> --out <dir> [--label "fill run on <date>"]

Each fill line gets `fill_run` (the fill spool's run dir name) and `fill_label`; the output is a
mixed-date spool, so aggregate it with --allow-mixed (the base lines carry no manifest hash, the fill
lines carry the fill run's).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def read(p: Path) -> list[dict]:
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", required=True, type=Path)
    ap.add_argument("--fill", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--label", default="")
    a = ap.parse_args(argv)
    if (a.out / "spool" / "trials.jsonl").resolve() in (a.base.resolve(), a.fill.resolve()):
        print(f"--out {a.out} would overwrite a source spool; give another directory", file=sys.stderr)
        return 2
    base, fill = read(a.base), read(a.fill)
    cells = {(r["task"], r["arm"], r.get("agent", "claude")) for r in fill}
    run = a.fill.resolve().parent.parent.name
    kept = [r for r in base if (r["task"], r["arm"], r.get("agent", "claude")) not in cells]
    for r in fill:
        r["fill_run"], r["fill_label"] = run, a.label
    out = a.out / "spool" / "trials.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in kept + fill), encoding="utf-8")
    print(json.dumps({"base_lines": len(base), "replaced": len(base) - len(kept), "fill_lines": len(fill),
                      "cells": sorted("/".join(c) for c in cells), "out": str(out)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
