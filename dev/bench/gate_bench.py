"""Shared runner and scorer for TA-10 single-word rule-gate benchmarks."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def section(path: Path, heading: str, end: str) -> str:
    """Return the trimmed Markdown section starting after `heading` up to `end`."""
    return path.read_text(encoding="utf-8").split(f"\n{heading}\n", 1)[1].split(end, 1)[0].strip()


def digest(sources: dict[str, str]) -> dict[str, str]:
    """Return short SHA-256 digests keyed by source variant name."""
    return {name: hashlib.sha256(text.encode("utf-8")).hexdigest()[:16] for name, text in sources.items()}


def ask(prompt: str, model: str, system_prompt: str | None = None, runner: str = "claude") -> str:
    """Invoke headless `claude -p` or `agy -p` with tools/settings disabled and return normalized text."""
    if runner == "agy":
        full = f"{system_prompt}\n\n{prompt}" if system_prompt else prompt
        cmd = ["agy", f"-p={full}", "--output-format", "json", "--disable-slash-commands", "--model", model,
               "--print-timeout", "120s"]
        last_err = ""
        for _ in range(3):
            with tempfile.TemporaryDirectory() as cwd:
                proc = subprocess.run(cmd, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180)
            if proc.returncode == 0:
                obj = json.loads(proc.stdout)
                text = obj.get("response") or ""
                return text.strip().strip("`\"' .").lower()
            last_err = (proc.stderr or proc.stdout).strip()[:300]
        raise SystemExit(f"agy failed ({proc.returncode}): {last_err}")
    cmd = ["claude", "-p", "--model", model, "--tools", "", "--setting-sources", "", "--no-session-persistence"]
    if system_prompt:
        # Benches that supply long rule tables can trigger Claude Code's built-in strict JSON format instructions;
        # overriding the system prompt enforces one bare word without injecting task rules.
        cmd.extend(["--system-prompt", system_prompt])
    with tempfile.TemporaryDirectory() as cwd:
        proc = subprocess.run(cmd, input=prompt, cwd=cwd, capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        raise SystemExit(f"claude failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()[:300]}")
    return proc.stdout.strip().strip("`\"' .").lower()


def run(
    corpus: dict,
    model: str,
    sources: dict[str, str],
    prompt: str,
    system_prompt: str | None = None,
    runner: str = "claude",
) -> dict:
    """Execute `corpus` across all `sources` and record normalized model picks."""
    jobs = [
        ((name, case["id"]), prompt.format(rules=rules, situation=case["situation"]))
        for name, rules in sources.items()
        for case in corpus["cases"]
        for _ in range(corpus["samples"])
    ]
    with ThreadPoolExecutor(max_workers=4) as pool:
        picks = list(pool.map(lambda job: ask(job[1], model, system_prompt=system_prompt, runner=runner), jobs))
    answers: dict[str, dict[str, list[str]]] = {name: {} for name in sources}
    for ((name, case_id), _), pick in zip(jobs, picks):
        answers[name].setdefault(case_id, []).append(pick)
    return {"bench": corpus["id"], "digest": digest(sources), "model": model, "answers": answers}


def passes(source: str, side: str, pick: str, positive: str, answers: tuple[str, ...]) -> bool:
    """Return True if `pick` satisfies the expected `side` under `source`."""
    accepted = side.split("|")  # a case may allow either of two answers
    if source == "router":
        # The always-on summary may send the agent to look up the full rule, but never to the wrong side.
        return pick in answers and pick != ("ask" if side == positive else positive)
    return pick in accepted


def score(
    corpus: dict,
    results: dict,
    current_digest: dict[str, str],
    positive: str,
    answers: tuple[str, ...],
) -> dict:
    """Grade recorded bench answers and check whether the rule text digest is current."""
    failures, total = [], 0
    for source in current_digest:
        for case in corpus["cases"]:
            picks = results["answers"].get(source, {}).get(case["id"]) or []
            total += len(picks)
            if len(picks) != corpus["samples"]:
                failures.append({"source": source, "case": case["id"], "why": f"{len(picks)} answer(s)"})
            failures += [
                {"source": source, "case": case["id"], "why": f"{case['side']}: answered {pick}"}
                for pick in picks
                if not passes(source, case["side"], pick, positive, answers)
            ]
    return {
        "model": results.get("model"),
        "answers": total,
        "failures": failures,
        "current": results.get("digest") == current_digest,
        "pass": not failures,
    }


def main(
    corpus_path: Path,
    description: str | None,
    prompt: str,
    sources_fn: Callable[[], dict[str, str]],
    positive: str,
    answers: tuple[str, ...],
    system_prompt: str | None = None,
) -> int:
    """Run CLI `--run` or `--results` mode for a TA-10 rule-gate benchmark."""
    ap = argparse.ArgumentParser(description=description, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run", action="store_true")
    mode.add_argument("--results")
    ap.add_argument("--out", help="where --run writes the results")
    ap.add_argument("--model", default="sonnet")
    ap.add_argument("--runner", choices=("claude", "agy"), default="claude")
    args = ap.parse_args()
    if args.run and not args.out:
        ap.error("--run needs --out")
    corpus = json.loads(corpus_path.read_text(encoding="utf-8"))
    source_texts = sources_fn()
    if args.run:
        results = run(corpus, args.model, source_texts, prompt, system_prompt=system_prompt, runner=args.runner)
        Path(args.out).write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    else:
        results = json.loads(Path(args.results).read_text(encoding="utf-8"))
    report = score(corpus, results, digest(source_texts), positive, answers)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["pass"] and report["current"] else 1
