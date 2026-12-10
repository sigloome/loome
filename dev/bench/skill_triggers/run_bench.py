#!/usr/bin/env python3
"""Skill trigger bench (TA-10): does a skill get picked where it should, and only there?

Each case is one headless call that sees the names and descriptions of loome's core skills, a context line
and the user's message, and names the skill to load first (or `none`).

    python3 -B dev/bench/skill_triggers/run_bench.py --run --out <results.json> [--samples 2] [--model sonnet]
    python3 -B dev/bench/skill_triggers/run_bench.py --results <results.json>

`--run` needs the `claude` CLI and spends quota; scoring does not. The results keep a digest of the
skill's description: after the description changes, run again.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
CORPUS = HERE / "corpus.json"

PROMPT = """You are a coding agent. Below are the skills you can load. Choose the one skill to load first for the
user's message, or "none" when no skill covers it.

Skills:
{skills}

Context: {context}
User's message: {message}

Reply with the skill's name only."""


def descriptions() -> dict[str, str]:
    out = {}
    for md in sorted(REPO.glob("core/skills/*/SKILL.md")):
        found = re.search(r"(?m)^description: (.+)$", md.read_text(encoding="utf-8"))
        if found:
            out[md.parent.name] = found.group(1).strip()
    return out


def digest(skill: str) -> str:
    return hashlib.sha256(descriptions()[skill].encode("utf-8")).hexdigest()[:16]


def ask(prompt: str, model: str) -> str:
    with tempfile.TemporaryDirectory() as cwd:
        proc = subprocess.run(["claude", "-p", "--model", model, "--tools", "", "--setting-sources", "",
                               "--no-session-persistence"],
                              input=prompt, cwd=cwd, capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        raise SystemExit(f"claude failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()[:300]}")
    return proc.stdout.strip().strip("`\"' .")


def run(corpus: dict, model: str, samples: int) -> dict:
    skills = "\n".join(f"- {name}: {text}" for name, text in descriptions().items())
    jobs = [(c["id"], PROMPT.format(skills=skills, context=c["context"], message=c["message"]))
            for c in corpus["cases"] for _ in range(samples)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        picks = list(pool.map(lambda j: ask(j[1], model), jobs))
    answers: dict[str, list[str]] = {}
    for (case, _), pick in zip(jobs, picks):
        answers.setdefault(case, []).append(pick)
    return {"bench": corpus["id"], "skill": corpus["skill"], "description": digest(corpus["skill"]),
            "model": model, "answers": answers}


def score(corpus: dict, results: dict) -> dict:
    skill, failures, total = corpus["skill"], [], 0
    for case in corpus["cases"]:
        picks = results["answers"].get(case["id"]) or []
        if not picks:
            failures.append({"case": case["id"], "why": "no answer"})
        for pick in picks:
            total += 1
            if (pick == skill) != (case["side"] == "apply"):
                failures.append({"case": case["id"], "why": f"{case['side']}: picked {pick}"})
    return {"skill": skill, "model": results.get("model"), "answers": total, "failures": failures,
            "current": results.get("description") == digest(skill), "pass": not failures}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run", action="store_true")
    mode.add_argument("--results")
    ap.add_argument("--out", help="where --run writes the results")
    ap.add_argument("--model", default="sonnet")
    ap.add_argument("--samples", type=int, default=2)
    args = ap.parse_args()
    if args.run and not args.out:
        ap.error("--run needs --out")
    corpus = json.loads(CORPUS.read_text(encoding="utf-8"))
    if args.run:
        results = run(corpus, args.model, args.samples)
        Path(args.out).write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    else:
        results = json.loads(Path(args.results).read_text(encoding="utf-8"))
    report = score(corpus, results)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["pass"] and report["current"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
