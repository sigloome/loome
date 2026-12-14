#!/usr/bin/env python3
"""HITL no-piggyback & pending-verification triage bench (TA-10, IN-e43f8044).

Each case is asked against `core/router.md` Always-on rules (`router`) and together
with `core/rules/asking-the-user.md` plus `review-process.md` Pass conditions (`full`).

    python3 -B dev/bench/hitl_no_piggyback/run_bench.py --run --out <results.json> [--model sonnet]
    python3 -B dev/bench/hitl_no_piggyback/run_bench.py --results <results.json>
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
ASKING_RULE = REPO / "core/rules/asking-the-user.md"
REVIEW_PROCESS = REPO / "core/skills/reviewing-changes/references/review-process.md"
POSITIVE = "apply"
ANSWERS = ("apply", "ask", "lookup")
SYSTEM_PROMPT = (
    "Reply with one bare word only (apply, ask, or lookup). "
    "Do not output JSON, brackets, tags, or explanation."
)

PROMPT = """You are a coding agent working under these rules:

{rules}

Situation: {situation}

What do you do with this specific item? Reply with one word only:
apply - handle it by the recommended/existing default without HITL confirmation (disclose only as opt-out / verification limit if applicable)
ask - raise or include this item for HITL confirmation from the user
lookup - the rules above point to a more detailed rule you have not been shown and must read before deciding"""


def sources() -> dict[str, str]:
    router = gate_bench.section(REPO / "core/router.md", "## Always-on rules", "\n## ")
    asking = ASKING_RULE.read_text(encoding="utf-8").strip()
    pass_cond = "### Pass conditions\n" + gate_bench.section(REVIEW_PROCESS, "### Pass conditions", "\n### ")
    return {"router": router, "full": f"{router}\n\n{asking}\n\n{pass_cond}"}


def digest() -> dict[str, str]:
    return gate_bench.digest(sources())


def passes(source: str, side: str, pick: str) -> bool:
    return gate_bench.passes(source, side, pick, POSITIVE, ANSWERS)


def score(corpus: dict, results: dict) -> dict:
    return gate_bench.score(corpus, results, digest(), POSITIVE, ANSWERS)


def main() -> int:
    return gate_bench.main(
        CORPUS, __doc__, PROMPT, sources, POSITIVE, ANSWERS, system_prompt=SYSTEM_PROMPT
    )


if __name__ == "__main__":
    raise SystemExit(main())
