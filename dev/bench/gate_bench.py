"""Shared runner and scorer for TA-10 single-word rule-gate benchmarks."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from core.runner.port import RunnerRequest  # noqa: E402
from core.runner.registry import discover_runners  # noqa: E402

RUNNER_ALIASES = {
    "claude": "claude-code",
    "agy": "antigravity",
}


def section(path: Path, heading: str, end: str) -> str:
    """Return the trimmed Markdown section starting after `heading` up to `end`."""
    return path.read_text(encoding="utf-8").split(f"\n{heading}\n", 1)[1].split(end, 1)[0].strip()


def digest(sources: dict[str, str]) -> dict[str, str]:
    """Return short SHA-256 digests keyed by source variant name."""
    return {name: hashlib.sha256(text.encode("utf-8")).hexdigest()[:16] for name, text in sources.items()}


def _resolve_runner(name: str):
    runners = discover_runners(REPO / "adapters")
    host = RUNNER_ALIASES.get(name, name)
    runner = runners.get(host)
    if runner is None:
        raise SystemExit(f"unknown runner {name!r}; available: {', '.join(sorted(runners))}")
    return host, runner


def ask(prompt: str, model: str, system_prompt: str | None = None, runner: str = "claude") -> str:
    """Invoke a headless runner via `discover_runners` with tools/settings disabled and return normalized text."""
    host, adapter = _resolve_runner(runner)
    scrub = set(getattr(adapter, "scrub_env", ()) or ())
    proc_env = {k: v for k, v in os.environ.items() if k not in scrub}
    attempts = 3 if host == "antigravity" else 1
    last_err = ""
    for _ in range(attempts):
        with tempfile.TemporaryDirectory() as cwd:
            # Leave write_access=None with tools=(): Claude keeps --tools "", Codex uses --sandbox read-only,
            # and Agy stays in bare single-turn -p --disable-slash-commands mode without loading user settings.
            req = RunnerRequest(
                prompt=prompt,
                cwd=Path(cwd),
                model=model,
                system_prompt=system_prompt or "",
                replace_system_prompt=True,
                tools=(),
                write_access=None,
                persist_session=False,
                disable_slash_commands=True,
                setting_sources=(),
                timeout=120,
            )
            argv = adapter.build_argv(req)
            proc = subprocess.run(
                argv, cwd=cwd, env=proc_env, input="",
                capture_output=True, text=True, timeout=300,
                start_new_session=True,
            )
        res = adapter.parse_output(proc.stdout, proc.returncode)
        if proc.returncode == 0 and not res.is_error:
            return res.text.strip().strip("`\"' .").lower()
        last_err = (res.error_message or proc.stderr or proc.stdout).strip()[:300]
    raise SystemExit(f"{host} failed ({proc.returncode}): {last_err}")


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
    runners = discover_runners(REPO / "adapters")
    runner_choices = sorted({*runners, *RUNNER_ALIASES})
    ap.add_argument("--runner", choices=runner_choices, default="claude")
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
