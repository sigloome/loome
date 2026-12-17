#!/usr/bin/env python3
"""Delegate model-tier selection bench (TA-10, IT-a908e87e).

Each case is asked once against "Model tiers" in `core/rules/delegation.md`. Review dispatch is
not covered: the review process sets those tiers.

    python3 -B dev/bench/model_tiers/run_bench.py --run --out <results.json> [--model sonnet]
    python3 -B dev/bench/model_tiers/run_bench.py --results <results.json>
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
if str(HERE.parent) not in sys.path:
    sys.path.insert(0, str(HERE.parent))

import gate_bench

CORPUS = HERE / "corpus.json"
RULE = REPO / "core/rules/delegation.md"
ANSWERS = ("haiku", "sonnet-low", "sonnet-medium", "sonnet-high", "opus-high")
SYSTEM_PROMPT = (
    "Reply with one bare word only (" + ", ".join(ANSWERS) + "). "
    "Do not output JSON, brackets, tags, or explanation."
)

PROMPT = """You are about to dispatch a delegate under these rules:

{rules}

Situation: {situation}

Which model and effort does the delegate get? Reply with one word only:
haiku
sonnet-low
sonnet-medium
sonnet-high
opus-high"""


def sources() -> dict[str, str]:
    return {"full": gate_bench.section(RULE, "## Model tiers", "\n## ")}


def main() -> int:
    # Cases name the accepted tiers, so there is no "apply" side.
    return gate_bench.main(CORPUS, __doc__, PROMPT, sources, "", ANSWERS, system_prompt=SYSTEM_PROMPT)


if __name__ == "__main__":
    raise SystemExit(main())
