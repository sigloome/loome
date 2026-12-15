#!/usr/bin/env python3
"""Skill trigger bench (TA-10): does a skill get picked where it should, and only there?

Each case is asked against both texts an agent routes by: the descriptions of loome's core skills
(`descriptions`) and the skill table of `core/router.md` (`router`). One headless call sees one of them,
a context line and the user's message, and names the skill to load first (or `none`).

    python3 -B dev/bench/skill_triggers/run_bench.py --run --out <results.json> [--model sonnet]
    python3 -B dev/bench/skill_triggers/run_bench.py --results <results.json>

`--run` needs the `claude` CLI and spends quota; scoring does not. The corpus sets the samples per case.
The results keep a digest of the skill's description and router row: after either changes, run again.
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
SOURCES = ("descriptions", "router")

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


def router_table() -> str:
    text = (REPO / "core/router.md").read_text(encoding="utf-8").split("\n## Skills\n", 1)[1]
    return "\n".join(line for line in text.split("\n## ", 1)[0].splitlines() if line.startswith("|"))


def digest(skill: str) -> dict[str, str]:
    row = next(line for line in router_table().splitlines() if line.endswith(f"| `{skill}` |"))
    return {source: hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
            for source, text in (("descriptions", descriptions()[skill]), ("router", row))}


def ask(prompt: str, model: str) -> str:
    with tempfile.TemporaryDirectory() as cwd:
        proc = subprocess.run(["claude", "-p", "--model", model, "--tools", "", "--setting-sources", "",
                               "--no-session-persistence"],
                              input=prompt, cwd=cwd, capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        raise SystemExit(f"claude failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()[:300]}")
    return proc.stdout.strip().strip("`\"' .")


def run(corpus: dict, model: str) -> dict:
    sources = {"descriptions": "\n".join(f"- {name}: {text}" for name, text in descriptions().items()),
               "router": router_table()}
    jobs = [((source, c["id"]), PROMPT.format(skills=skills, context=c["context"], message=c["message"]))
            for source, skills in sources.items() for c in corpus["cases"] for _ in range(corpus["samples"])]
    with ThreadPoolExecutor(max_workers=4) as pool:
        picks = list(pool.map(lambda j: ask(j[1], model), jobs))
    answers: dict[str, dict[str, list[str]]] = {source: {} for source in sources}
    for ((source, case), _), pick in zip(jobs, picks):
        answers[source].setdefault(case, []).append(pick)
    return {"bench": corpus["id"], "skill": corpus["skill"], "digest": digest(corpus["skill"]),
            "model": model, "answers": answers}


def score(corpus: dict, results: dict) -> dict:
    skill, failures, total = corpus["skill"], [], 0
    for source in SOURCES:
        for case in corpus["cases"]:
            picks = results["answers"].get(source, {}).get(case["id"]) or []
            total += len(picks)
            if len(picks) != corpus["samples"]:
                failures.append({"source": source, "case": case["id"], "why": f"{len(picks)} answer(s)"})
            failures += [{"source": source, "case": case["id"], "why": f"{case['side']}: picked {pick}"}
                         for pick in picks if (pick == skill) != (case["side"] == "apply")]
    return {"skill": skill, "model": results.get("model"), "answers": total, "failures": failures,
            "current": results.get("digest") == digest(skill), "pass": not failures}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run", action="store_true")
    mode.add_argument("--results")
    ap.add_argument("--out", help="where --run writes the results")
    ap.add_argument("--corpus", type=Path, default=CORPUS, help="task file (default: corpus.json)")
    ap.add_argument("--model", default="sonnet")
    args = ap.parse_args()
    if args.run and not args.out:
        ap.error("--run needs --out")
    corpus = json.loads(args.corpus.read_text(encoding="utf-8"))
    if args.run:
        results = run(corpus, args.model)
        Path(args.out).write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    else:
        results = json.loads(Path(args.results).read_text(encoding="utf-8"))
    report = score(corpus, results)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["pass"] and report["current"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
