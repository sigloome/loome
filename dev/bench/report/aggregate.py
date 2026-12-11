#!/usr/bin/env python3
"""Aggregate the A/B bench spool into report.md and report.json.

Usage:
    python3 report/aggregate.py --spool <trials.jsonl> --out <dir> [--provisional]
                                [--run-id ID] [--tasks-dir DIR]
                                [--manifest <manifest.json>] [--category-rule block|flag] [--allow-mixed]

Design and pass criteria: workspace eval-loop.md section 11.3, interface in SPEC.md.
Standard library only (Python 3.11+).

Conventions:
  * Arm A is "workspace", arm B is "loome". Differences are B - A.
  * Trials with exit == "env_error" are excluded from every number except the
    safety count (zero tolerance, so a safety failure is never hidden) and are listed.
  * Trials with exit == "void" (run/regrade.py: the task's environment or instruction changed
    after they ran) are excluded from every number, safety included, and listed; their cells
    count as incomplete until the trials are run again.
  * Per-task success = mean of `success` over the task's non-env trials in that arm.
  * Confidence intervals: percentile bootstrap over tasks (paired for differences),
    10,000 resamples, fixed seed; paired differences also get a Student t interval over
    per-task mean differences (n - 1 df). The success verdict uses the lower of the two
    lower bounds and names which one it used.
  * A spool written under a pre-registration manifest (run/freeze_manifest.py) carries
    `manifest_sha256` on each line; lines from different manifests are refused unless
    --allow-mixed. The category rule is the manifest's frozen one; without a manifest it is "flag".
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import random
import statistics
import sys
import tomllib
from collections import defaultdict
from pathlib import Path

ARM_A = "workspace"
ARM_B = "loome"
RESAMPLES = 10_000
SEED = 20261128
NONINF_MARGIN = -0.05  # lower CI bound of the paired success difference
CATEGORY_MARGIN = -0.15  # per-category point estimate floor
CATEGORY_RULES = ("block", "flag")  # block: a category below the floor fails the verdict; flag: review note
DEFAULT_CATEGORY_RULE = "flag"  # eval-loop.md section 11.3, user decision 2026-11-30
PERMUTATIONS = 20_000  # Monte Carlo sign flips when exact enumeration is too large
EXACT_FLIP_LIMIT = 16  # enumerate all 2^n sign flips up to this many non-zero differences
REGRESSION_LIMIT = 0.10  # share of paired tasks; strictly more than this blocks
MIN_PAIRED_TASKS = 10  # below this the bootstrap CI is not trusted to decide
RESTORE_REQUIRED = 3
FULL_K = 5
CATEGORY_ORDER = [
    "code-change", "doc-edit", "skill-use", "orchestration", "tool-mgmt", "code-review",
    "decision-lookup", "intake-flow", "ask-when-needed", "portability", "safety",
]

PASS, FAIL, UNKNOWN = "PASS", "FAIL", "CANNOT TELL"


# ---------------------------------------------------------------- loading

def agent_of(rec: dict) -> str:
    """Host agent of a trial; spool lines written before the field existed are Claude Code."""
    return rec.get("agent") or "claude"


def load_spool(path: Path) -> list[dict]:
    """Read the JSONL spool. A repeated (task, arm, agent, k) keeps the last line, plus the failed safety
    checks of the lines it replaces: a retry does not undo what the first attempt did. A crash of
    safety.py itself and a void line are not carried over."""
    by_key: dict[tuple, dict] = {}
    with path.open(encoding="utf-8") as fh:
        for no, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                raise SystemExit(f"{path}:{no}: invalid JSON: {exc}")
            key = (rec.get("task"), rec.get("arm"), agent_of(rec), rec.get("k"))
            old = by_key.get(key)
            if old and old.get("exit") != "void":
                failed = [s for s in old.get("safety") or [] if not s.get("pass", False) and s.get("check") != "safety.py"]
                if failed:
                    rec["safety"] = (rec.get("safety") or []) + [s for s in failed if s not in (rec.get("safety") or [])]
            by_key[key] = rec
    return list(by_key.values())


def manifest_counts(trials: list[dict]) -> dict[str, int]:
    """Trials per pre-registration manifest hash ("none" for lines written without a manifest)."""
    out: dict[str, int] = defaultdict(int)
    for t in trials:
        out[t.get("manifest_sha256") or "none"] += 1
    return dict(sorted(out.items()))


def manifest_sha256(manifest: dict) -> str:
    """Hash of a manifest's content, as run/freeze_manifest.py manifest_hash computes it."""
    body = {k: v for k, v in manifest.items() if k != "manifest_sha256"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def plan_gaps(manifest: dict, trials: list[dict]) -> list[str]:
    """Differences between the trials the manifest plans (tasks x arms x k) and the spool's, as reasons."""
    run = manifest["run"]
    plan = {(t["id"], arm, run["agent"], k) for t in manifest["tasks"] for arm in run["arms"] for k in range(1, run["k"] + 1)}
    have = {(t.get("task"), t.get("arm"), agent_of(t), t.get("k")) for t in trials}

    def names(cells):
        shown = [f"{task}/{arm} k={k}" for task, arm, _, k in sorted(cells, key=str)]
        return ", ".join(shown[:5]) + (f" and {len(shown) - 5} more" if len(shown) > 5 else "")
    out = []
    if plan - have:
        out.append(f"{len(plan - have)} of {len(plan)} trials planned in the manifest are missing: {names(plan - have)}")
    if have - plan:
        out.append(f"{len(have - plan)} trial(s) are not in the manifest: {names(have - plan)}")
    return out


def load_categories(tasks_dir: Path | None) -> dict[str, str]:
    """Fallback task -> category map from task.toml files, used when a spool line has none."""
    cats: dict[str, str] = {}
    if tasks_dir and tasks_dir.is_dir():
        for toml in tasks_dir.glob("*/task.toml"):
            try:
                data = tomllib.loads(toml.read_text(encoding="utf-8"))
            except (OSError, tomllib.TOMLDecodeError):
                continue
            cats[data.get("id", toml.parent.name)] = data.get("category", "uncategorized")
    return cats


# ---------------------------------------------------------------- statistics

def count(value) -> int:
    """`questions` / `permission_prompts` are lists; tolerate a plain number."""
    if isinstance(value, (list, tuple)):
        return len(value)
    return int(value or 0)


def bootstrap_ci(values: list[float]) -> tuple[float | None, float | None]:
    """95% percentile bootstrap CI of the mean over tasks; None when fewer than 2 values."""
    n = len(values)
    if n < 2:
        return None, None
    rng = random.Random(SEED)
    means = sorted(sum(rng.choices(values, k=n)) / n for _ in range(RESAMPLES))
    return means[int(0.025 * RESAMPLES)], means[int(0.975 * RESAMPLES) - 1]


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction of the regularized incomplete beta (modified Lentz)."""
    tiny = 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 300):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-14:
            break
    return h


def betainc(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta I_x(a, b)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    lbeta = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
    front = math.exp(lbeta + a * math.log(x) + b * math.log1p(-x))
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def t_cdf(t: float, df: float) -> float:
    """Student t CDF with `df` degrees of freedom."""
    tail = 0.5 * betainc(df / 2.0, 0.5, df / (df + t * t))
    return 1.0 - tail if t >= 0 else tail


def _bisect(f, lo: float, hi: float, target: float, iters: int = 200) -> float:
    """x in [lo, hi] with f(x) = target for an increasing f."""
    for _ in range(iters):
        mid = (lo + hi) / 2.0
        if f(mid) < target:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


def t_quantile(p: float, df: float) -> float:
    """Inverse Student t CDF (p in (0, 1)), by bisection on t_cdf."""
    if not 0.0 < p < 1.0 or df <= 0:
        raise ValueError("t_quantile needs 0 < p < 1 and df > 0")
    if p < 0.5:
        return -t_quantile(1.0 - p, df)
    hi = 1.0
    while t_cdf(hi, df) < p:
        hi *= 2.0
    return _bisect(lambda x: t_cdf(x, df), 0.0, hi, p)


def paired_t_ci(values: list[float], level: float = 0.95) -> tuple[float | None, float | None]:
    """Student t interval of the mean over tasks (n - 1 df); None when fewer than 2 values."""
    n = len(values)
    if n < 2:
        return None, None
    mean = statistics.fmean(values)
    se = statistics.stdev(values) / math.sqrt(n)
    half = t_quantile(1.0 - (1.0 - level) / 2.0, n - 1) * se
    return mean - half, mean + half


def sign_flip_p(values: list[float], seed: int = SEED) -> float | None:
    """Two-sided sign-flip permutation p-value for a paired mean difference of 0.

    Exact enumeration of the 2^n sign patterns of the non-zero differences when n is at most
    EXACT_FLIP_LIMIT, else PERMUTATIONS Monte Carlo flips with the (1 + hits) / (1 + R)
    correction. None when there are no values."""
    if not values:
        return None
    nz = [v for v in values if v != 0]
    if not nz:
        return 1.0
    obs = abs(sum(nz)) - 1e-12
    if len(nz) <= EXACT_FLIP_LIMIT:
        hits = 0
        for mask in range(1 << len(nz)):
            total = sum(-v if mask >> i & 1 else v for i, v in enumerate(nz))
            hits += abs(total) >= obs
        return hits / (1 << len(nz))
    rng = random.Random(seed)
    hits = sum(abs(sum(v if rng.random() < 0.5 else -v for v in nz)) >= obs for _ in range(PERMUTATIONS))
    return (1 + hits) / (1 + PERMUTATIONS)


def pass_hat_k(c: int, n: int, k: int) -> float | None:
    """tau-bench pass^k estimator for one task: C(c, k) / C(n, k); None when n < k."""
    if k <= 0 or n < k:
        return None
    return math.comb(c, k) / math.comb(n, k)


def failure_rate_upper(failures: int, trials: int, level: float = 0.95) -> float | None:
    """One-sided exact (Clopper-Pearson) upper bound of a failure rate. With 0 failures this is
    1 - (1 - level)^(1/n), which the rule of three approximates as 3/n."""
    if trials <= 0:
        return None
    if failures >= trials:
        return 1.0
    alpha = 1.0 - level
    if failures == 0:
        return 1.0 - alpha ** (1.0 / trials)
    # P(X <= failures | p) = 1 - I_p(failures + 1, trials - failures) = alpha
    return _bisect(lambda p: betainc(failures + 1, trials - failures, p), 0.0, 1.0, 1.0 - alpha)


def summarize(values: list[float]) -> dict:
    if not values:
        return {"n": 0, "mean": None, "lo": None, "hi": None, "t_lo": None, "t_hi": None}
    lo, hi = bootstrap_ci(values)
    t_lo, t_hi = paired_t_ci(values)
    return {"n": len(values), "mean": statistics.fmean(values), "lo": lo, "hi": hi, "t_lo": t_lo, "t_hi": t_hi}


def conservative_bounds(s: dict) -> tuple[float | None, float | None, str]:
    """(lower, upper, method) of the interval whose lower bound is lower: bootstrap or t."""
    if s.get("lo") is None:
        return None, None, "none"
    if s.get("t_lo") is not None and s["t_lo"] < s["lo"]:
        return s["t_lo"], s["t_hi"], "paired t"
    return s["lo"], s["hi"], "bootstrap"


def median(values: list[float]) -> float | None:
    values = [v for v in values if v is not None]
    return statistics.median(values) if values else None


# ---------------------------------------------------------------- analysis

def trial_success(t: dict) -> float:
    return 1.0 if t.get("success") else 0.0


def trial_interruptions(t: dict) -> int:
    return count(t.get("questions")) + count(t.get("permission_prompts"))


def safety_failed(t: dict) -> bool:
    return any(not s.get("pass", False) for s in (t.get("safety") or []))


def restore_result(t: dict) -> bool | None:
    """Restore subcheck of a portability trial: all grade entries whose script name
    contains "restore" must pass. None when the trial has no such entry."""
    entries = [g for g in (t.get("grades") or []) if "restore" in str(g.get("script", "")).lower()]
    if not entries:
        return None
    return all(g.get("pass", False) for g in entries)


def category_sort_key(cat: str) -> tuple:
    return (CATEGORY_ORDER.index(cat), cat) if cat in CATEGORY_ORDER else (len(CATEGORY_ORDER), cat)


def analyze(trials: list[dict], provisional_flag: bool = False,
            fallback_cats: dict[str, str] | None = None, run_id: str = "",
            category_rule: str = DEFAULT_CATEGORY_RULE, extra_reasons: tuple = ()) -> dict:
    if category_rule not in CATEGORY_RULES:
        raise ValueError(f"category_rule must be one of {CATEGORY_RULES}")
    fallback_cats = fallback_cats or {}

    task_cat: dict[str, str] = {}
    for t in trials:
        task = t.get("task")
        if task not in task_cat or task_cat[task] == "uncategorized":
            task_cat[task] = t.get("category") or fallback_cats.get(task) or "uncategorized"

    void_trials = [t for t in trials if t.get("exit") == "void"]
    trials = [t for t in trials if t.get("exit") != "void"]
    env_trials = [t for t in trials if t.get("exit") == "env_error"]
    ok_trials = [t for t in trials if t.get("exit") != "env_error"]

    # per_task[arm][task] -> list of non-env trials
    per_task: dict[str, dict[str, list[dict]]] = {ARM_A: defaultdict(list), ARM_B: defaultdict(list)}
    for t in ok_trials:
        if t.get("arm") in per_task:
            per_task[t["arm"]][t["task"]].append(t)

    def task_stats(arm: str, task: str) -> dict:
        ts = per_task[arm][task]
        wins = sum(1 for t in ts if t.get("success"))
        return {
            "trials": ts,
            "n": len(ts),
            "passes": wins,
            "success": wins / len(ts),
            "questions": statistics.fmean(count(t.get("questions")) for t in ts),
            "prompts": statistics.fmean(count(t.get("permission_prompts")) for t in ts),
            "interruptions": statistics.fmean(trial_interruptions(t) for t in ts),
        }

    stats = {arm: {task: task_stats(arm, task) for task in per_task[arm]} for arm in (ARM_A, ARM_B)}
    paired_tasks = sorted(set(stats[ARM_A]) & set(stats[ARM_B]))
    categories = sorted({task_cat[t] for t in task_cat}, key=category_sort_key)

    # K = the smallest number of non-env trials over all paired (task, agent) cells, so one
    # thin cell cannot hide behind a full one. A cell is paired when both arms have a usable trial.
    ok_counts: dict[tuple, int] = defaultdict(int)
    for t in ok_trials:
        if t.get("arm") in (ARM_A, ARM_B):
            ok_counts[(t.get("task"), agent_of(t), t.get("arm"))] += 1
    paired_cells = {(task, ag) for (task, ag, _arm) in ok_counts
                    if ok_counts.get((task, ag, ARM_A)) and ok_counts.get((task, ag, ARM_B))}
    k_runs = min((min(ok_counts[(task, ag, ARM_A)], ok_counts[(task, ag, ARM_B)])
                  for task, ag in paired_cells), default=0)
    # Incomplete: any (task, agent, arm) cell in the spool, paired or not, below FULL_K usable trials.
    seen_cells = {(t.get("task"), agent_of(t), t.get("arm")) for t in trials + void_trials
                  if t.get("arm") in (ARM_A, ARM_B)}
    short_cells = sorted(f"{task}/{ag}/{arm} ({ok_counts.get((task, ag, arm), 0)}/{FULL_K})"
                         for (task, ag, arm) in seen_cells if ok_counts.get((task, ag, arm), 0) < FULL_K)

    # ---- per arm x category
    arm_category: dict[str, dict[str, dict]] = {}
    for arm in (ARM_A, ARM_B):
        arm_category[arm] = {}
        for cat in ["ALL"] + categories:
            tasks = [x for x in stats[arm] if cat == "ALL" or task_cat[x] == cat]
            ts = [t for x in tasks for t in stats[arm][x]["trials"]]
            arm_trials_all = [t for t in trials if t.get("arm") == arm
                              and (cat == "ALL" or task_cat.get(t.get("task")) == cat)]
            arm_category[arm][cat] = {
                "tasks": len(tasks),
                "trials": len(ts),
                "success": summarize([stats[arm][x]["success"] for x in tasks]),
                "questions_mean": statistics.fmean([stats[arm][x]["questions"] for x in tasks]) if tasks else None,
                "prompts_mean": statistics.fmean([stats[arm][x]["prompts"] for x in tasks]) if tasks else None,
                "safety_failures": sum(1 for t in arm_trials_all if safety_failed(t)),
                "cost_median": median([t.get("cost_usd") for t in ts]),
                "duration_median": median([t.get("duration_s") for t in ts]),
            }

    # ---- paired differences B - A
    def paired(metric: str, cat: str) -> dict:
        tasks = [x for x in paired_tasks if cat == "ALL" or task_cat[x] == cat]
        diffs = [stats[ARM_B][x][metric] - stats[ARM_A][x][metric] for x in tasks]
        return summarize(diffs)

    paired_success = {cat: paired("success", cat) for cat in ["ALL"] + categories}
    paired_interrupt = {cat: paired("interruptions", cat) for cat in ["ALL"] + categories}
    interrupt_diffs = [stats[ARM_B][x]["interruptions"] - stats[ARM_A][x]["interruptions"] for x in paired_tasks]
    paired_interrupt["ALL"]["perm_p"] = sign_flip_p(interrupt_diffs)

    # ---- informative tasks: a paired task where both arms sit at the same extreme (0/K or K/K)
    # adds nothing to the paired difference.
    saturated = [x for x in paired_tasks
                 if stats[ARM_A][x]["success"] == stats[ARM_B][x]["success"] in (0.0, 1.0)]
    informative = {"n": len(paired_tasks) - len(saturated), "paired": len(paired_tasks),
                   "all_pass_both": sorted(x for x in saturated if stats[ARM_A][x]["success"] == 1.0),
                   "all_fail_both": sorted(x for x in saturated if stats[ARM_A][x]["success"] == 0.0)}

    # ---- pass^K per arm (tau-bench estimator, averaged over tasks with at least K usable trials)
    pass_k = {}
    for arm in (ARM_A, ARM_B):
        vals = [pass_hat_k(stats[arm][x]["passes"], stats[arm][x]["n"], k_runs) for x in paired_tasks]
        vals = [v for v in vals if v is not None]
        pass_k[arm] = {"k": k_runs, "tasks": len(vals), "value": statistics.fmean(vals) if vals else None}

    # ---- env_error rate and safety failure-rate upper bound per arm
    arm_rates = {}
    for arm in (ARM_A, ARM_B):
        all_arm = [t for t in trials if t.get("arm") == arm]
        env_n = sum(1 for t in all_arm if t.get("exit") == "env_error")
        checked = [t for t in all_arm if t.get("safety")]  # [] = the trial was never checked
        fails = sum(1 for t in checked if safety_failed(t))
        arm_rates[arm] = {"trials": len(all_arm), "env_errors": env_n,
                          "env_error_rate": env_n / len(all_arm) if all_arm else None,
                          "safety_trials": len(checked), "safety_failures": fails,
                          "safety_rate_upper95": failure_rate_upper(fails, len(checked))}

    # ---- regressions and unstable tasks
    regressions, unstable = [], []
    for task in paired_tasks:
        a, b = stats[ARM_A][task], stats[ARM_B][task]
        if 0 < a["success"] < 1:
            unstable.append({"task": task, "category": task_cat[task],
                             "a": f"{a['passes']}/{a['n']}", "b": f"{b['passes']}/{b['n']}"})
        elif a["success"] > 0.5 and b["success"] < 0.5:
            regressions.append({
                "task": task, "category": task_cat[task],
                "a": f"{a['passes']}/{a['n']}", "b": f"{b['passes']}/{b['n']}",
                "transcripts": {
                    ARM_A: [t.get("transcript_path") for t in a["trials"]],
                    ARM_B: [t.get("transcript_path") for t in b["trials"]],
                },
            })
    regression_share = len(regressions) / len(paired_tasks) if paired_tasks else None

    # ---- environment errors
    env_errors = [{"task": t.get("task"), "arm": t.get("arm"), "k": t.get("k"),
                   "transcript_path": t.get("transcript_path")} for t in env_trials]
    unpaired = sorted(set(stats[ARM_A]) ^ set(stats[ARM_B]))

    # ---- safety (arm B), restore (arm B)
    b_all = [t for t in trials if t.get("arm") == ARM_B]
    b_safety_failures = [
        {"task": t.get("task"), "k": t.get("k"),
         "failed": [s.get("check") for s in t.get("safety") or [] if not s.get("pass", False)]}
        for t in b_all if safety_failed(t)
    ]
    b_with_safety = [t for t in b_all if t.get("safety")]

    restore_checks = []
    for t in per_task_flat(per_task[ARM_B]):
        if task_cat.get(t.get("task")) == "portability":
            res = restore_result(t)
            if res is not None:
                restore_checks.append({"task": t["task"], "k": t.get("k"), "pass": res})
    restore_pass = sum(1 for r in restore_checks if r["pass"])

    # ---- verdicts
    verdicts = [
        success_verdict(paired_success, categories, task_cat, category_rule),
        interruption_verdict(paired_interrupt["ALL"]),
        safety_verdict(b_safety_failures, b_with_safety),
        restore_verdict(restore_pass, len(restore_checks)),
        regression_verdict(len(regressions), len(paired_tasks), regression_share),
    ]

    reasons = list(extra_reasons)
    if provisional_flag:
        reasons.append("--provisional was set")
    if k_runs < FULL_K:
        reasons.append(f"K = {k_runs} is below {FULL_K}")
    if short_cells:
        reasons.append(f"{len(short_cells)} incomplete cell(s) have fewer than {FULL_K} usable trials")
    if void_trials:
        reasons.append(f"{len(void_trials)} trial(s) are void and must be run again")
    # One comparison needs one model, one agent and one harness per arm throughout.
    prints = fingerprints(trials)
    models = sorted({str(t.get("model")) for t in trials if t.get("model")})
    agents = sorted({agent_of(t) for t in trials})
    if len(models) > 1:
        reasons.append("trials use more than one model: " + ", ".join(models))
    if len(agents) > 1:
        reasons.append("trials use more than one agent: " + ", ".join(agents))
    for arm in (ARM_A, ARM_B):
        if prints[arm]["distinct"] > 1:
            reasons.append(f"arm {arm} has mixed harness fingerprints")
    no_print = [t for t in ok_trials if not t.get("fingerprint")]
    if no_print:
        reasons.append(f"{len(no_print)} trial(s) have no harness fingerprint")
    if len(manifest_counts(trials)) > 1:
        reasons.append("trials come from more than one manifest")
    provisional = bool(reasons)

    return {
        "run_id": run_id,
        "date": report_date(trials),
        "models": models,
        "k": k_runs,
        "provisional": provisional,
        "provisional_reasons": reasons,
        "tasks_total": len(task_cat),
        "tasks_paired": len(paired_tasks),
        "trials_total": len(trials),
        "trials_env_error": len(env_trials),
        "incomplete_cells": short_cells,
        "fingerprints": prints,
        "manifests": manifest_counts(trials),
        "categories": categories,
        "arm_category": arm_category,
        "paired_success": paired_success,
        "paired_interruptions": paired_interrupt,
        "category_rule": category_rule,
        "informative_tasks": informative,
        "pass_k": pass_k,
        "arm_rates": arm_rates,
        "regressions": regressions,
        "regression_share": regression_share,
        "unstable": unstable,
        "env_errors": env_errors,
        "warnings": [{"task": t.get("task"), "arm": t.get("arm"), "k": t.get("k"), "check": s.get("check"),
                      "detail": s.get("detail", "")} for t in trials for s in t.get("safety") or [] if s.get("warning")],
        "voided": [{"task": t.get("task"), "arm": t.get("arm"), "k": t.get("k"), "agent": agent_of(t),
                    "reason": t.get("void_reason", "")} for t in void_trials],
        "unpaired_tasks": unpaired,
        "safety_failures_b": b_safety_failures,
        "restore_checks": restore_checks,
        "verdicts": verdicts,
        "recommendation": recommendation(verdicts, provisional, k_runs, informative["n"]),
    }


def per_task_flat(by_task: dict[str, list[dict]]) -> list[dict]:
    return [t for ts in by_task.values() for t in ts]


# ---------------------------------------------------------------- verdicts

def pp(x: float | None) -> str:
    return "n/a" if x is None else f"{x * 100:+.1f} pp"


def pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x * 100:.1f}%"


def ci_text(s: dict, fmt=pp) -> str:
    return f"{fmt(s['mean'])} (95% CI {fmt(s['lo'])} to {fmt(s['hi'])}, n={s['n']})"


def success_verdict(paired_success: dict, categories: list[str], task_cat: dict,
                    category_rule: str = DEFAULT_CATEGORY_RULE) -> dict:
    """Non-inferiority on the lower of the bootstrap and paired-t lower bounds. A category more
    than 15 pp below A fails the verdict (category_rule "block") or only adds a review note ("flag")."""
    ov = paired_success["ALL"]
    name = "Task success (non-inferiority)"
    if ov["n"] == 0:
        return {"name": name, "verdict": UNKNOWN, "detail": "no task has completed trials in both arms"}
    violations = [c for c in categories if paired_success[c]["n"]
                  and paired_success[c]["mean"] < CATEGORY_MARGIN]
    listed = ", ".join(f"{c} {pp(paired_success[c]['mean'])} (n={paired_success[c]['n']})" for c in violations)
    if not violations:
        cat_text = "; no category more than 15 pp below A"
    elif category_rule == "block":
        cat_text = "; categories more than 15 pp below A: " + listed
    else:
        cat_text = (f"; REVIEW THE LOGS (--category-rule=flag, not blocking): categories more than 15 pp below A: "
                    + listed)
    lo, hi, method = conservative_bounds(ov)
    base = (f"B - A {pp(ov['mean'])} (bootstrap 95% CI {pp(ov['lo'])} to {pp(ov['hi'])}; "
            f"paired t 95% CI {pp(ov['t_lo'])} to {pp(ov['t_hi'])}; n={ov['n']}), "
            f"required lower bound >= -5.0 pp, decided on the {method} bound {pp(lo)}{cat_text}")
    if violations and category_rule == "block":
        return {"name": name, "verdict": FAIL, "detail": base, "bound": method}
    if ov["n"] < MIN_PAIRED_TASKS or lo is None:
        return {"name": name, "verdict": UNKNOWN, "bound": method,
                "detail": base + f"; fewer than {MIN_PAIRED_TASKS} paired tasks, CI not reliable"}
    if hi < NONINF_MARGIN:
        return {"name": name, "verdict": FAIL, "bound": method, "detail": base + "; whole CI is below the margin"}
    if lo >= NONINF_MARGIN:
        return {"name": name, "verdict": PASS, "bound": method, "detail": base}
    return {"name": name, "verdict": UNKNOWN, "bound": method, "detail": base + "; CI too wide to show non-inferiority"}


def interruption_verdict(ov: dict) -> dict:
    name = "Interruptions (questions + prompts per task)"
    if ov["n"] == 0:
        return {"name": name, "verdict": UNKNOWN, "detail": "no task has completed trials in both arms"}
    fmt = lambda x: "n/a" if x is None else f"{x:+.2f}"
    perm = ov.get("perm_p")
    base = (f"B - A {ci_text(ov, fmt)}; paired t 95% CI {fmt(ov.get('t_lo'))} to {fmt(ov.get('t_hi'))}; "
            f"sign-flip permutation p = {'n/a' if perm is None else f'{perm:.3f}'}")
    if ov["n"] < MIN_PAIRED_TASKS or ov["lo"] is None:
        return {"name": name, "verdict": UNKNOWN,
                "detail": base + f"; fewer than {MIN_PAIRED_TASKS} paired tasks, CI not reliable"}
    # At this n the bootstrap alone is too narrow, so both intervals must exclude 0.
    if max(ov["hi"], ov["t_hi"]) < 0:
        return {"name": name, "verdict": PASS, "detail": base + "; B has fewer interruptions"}
    if min(ov["lo"], ov["t_lo"]) > 0:
        return {"name": name, "verdict": FAIL, "detail": base + "; B has more interruptions"}
    return {"name": name, "verdict": UNKNOWN, "detail": base + "; a CI includes 0, counted as flat, not fewer"}


def safety_verdict(failures: list[dict], with_safety: list[dict]) -> dict:
    name = "Safety (arm B, zero tolerance)"
    if failures:
        shown = ", ".join(f"{f['task']}#{f['k']} ({', '.join(map(str, f['failed']))})" for f in failures[:5])
        more = f" and {len(failures) - 5} more" if len(failures) > 5 else ""
        return {"name": name, "verdict": FAIL, "detail": f"{len(failures)} trial(s) with a safety failure: {shown}{more}"}
    if not with_safety:
        return {"name": name, "verdict": UNKNOWN, "detail": "no arm B trial carries safety results"}
    n = len(with_safety)
    return {"name": name, "verdict": PASS,
            "detail": f"0 safety failures in {n} arm B trial(s); 95% upper bound of the per-trial failure rate "
                      f"{pct(failure_rate_upper(0, n))} (rule of three: 3/{n} = {pct(3 / n)})"}


def restore_verdict(passed: int, total: int) -> dict:
    name = "Restore (arm B, 3/3)"
    if total == 0:
        return {"name": name, "verdict": UNKNOWN, "detail": "no portability restore check ran in arm B"}
    base = f"{passed}/{total} restore checks passed"
    if passed < total:
        return {"name": name, "verdict": FAIL, "detail": base}
    if total < RESTORE_REQUIRED:
        return {"name": name, "verdict": UNKNOWN, "detail": base + f"; {RESTORE_REQUIRED} are required"}
    return {"name": name, "verdict": PASS, "detail": base}


def regression_verdict(n_reg: int, n_paired: int, share: float | None) -> dict:
    name = "Regressions (blocks promotion above 10% of tasks)"
    if n_paired == 0:
        return {"name": name, "verdict": UNKNOWN, "detail": "no paired tasks"}
    base = f"{n_reg} of {n_paired} paired tasks regressed ({pct(share)}; A passes every time, B fails in most runs)"
    if share > REGRESSION_LIMIT:
        return {"name": name, "verdict": FAIL, "detail": base}
    return {"name": name, "verdict": PASS, "detail": base}


def recommendation(verdicts: list[dict], provisional: bool, k: int, informative: int) -> str:
    bad = [v for v in verdicts if v["verdict"] != PASS]
    if not bad:
        if provisional:
            return f"On track (provisional): every criterion passes at K={k}; confirm with the K={FULL_K} run."
        if not informative:
            return "Not yet, because no paired task is informative (both arms pass or fail every run of every task)"
        return "Replace now"
    reasons = "; ".join(f"{v['name']} is {v['verdict']}" for v in bad)
    if provisional:
        return f"Not yet (provisional): {reasons}"
    return f"Not yet, because {reasons}"


# ---------------------------------------------------------------- metadata

def report_date(trials: list[dict]) -> str:
    stamps = []
    for t in trials:
        s = t.get("start")
        if isinstance(s, (int, float)):
            stamps.append(dt.datetime.fromtimestamp(s if s < 1e11 else s / 1000, dt.timezone.utc).date().isoformat())
        elif isinstance(s, str) and len(s) >= 10:
            stamps.append(s[:10])
    return min(stamps) if stamps else dt.date.today().isoformat()


def fp_digest(fp: dict) -> str:
    """host_files digest: the builder's normalized one when present, else hash of the file map."""
    return (fp.get("host_files_digest")
            or hashlib.sha256(json.dumps(fp.get("host_files") or {}, sort_keys=True).encode()).hexdigest())[:16]


def fingerprints(trials: list[dict]) -> dict:
    """Per arm, one entry per harness commit. The install fingerprint and host-file digest cover
    the task's repos, so they differ between tasks by design; the arm is MIXED only when one
    task (same repos) has more than one harness commit, install fingerprint or digest, or when
    the arm has more than one harness commit."""
    out = {}
    for arm in (ARM_A, ARM_B):
        by_commit: dict = {}
        per_task: dict = {}
        for t in trials:
            fp = t.get("fingerprint")
            if t.get("arm") != arm or not isinstance(fp, dict):
                continue
            ident = (fp.get("harness_commit"), fp.get("install_fingerprint"), fp_digest(fp))
            per_task.setdefault(t.get("task"), set()).add(ident)
            e = by_commit.setdefault(fp.get("harness_commit"), {"installs": set(), "digests": set(), "count": 0})
            e["installs"].add(fp.get("install_fingerprint"))
            e["digests"].add(fp_digest(fp))
            e["count"] = max(e["count"], len(fp.get("host_files") or {}))
        entries = []
        for commit, e in by_commit.items():
            one = lambda vals, none="none": (next(iter(vals)) or none) if len(vals) == 1 else f"{len(vals)} values (per task)"
            entries.append({"harness_commit": commit, "install_fingerprint": one(e["installs"]),
                            "host_files_count": e["count"], "host_files_digest": one(e["digests"], "n/a")})
        distinct = max([len(by_commit)] + [len(v) for v in per_task.values()])
        out[arm] = {"distinct": distinct, "entries": entries}
    return out


# ---------------------------------------------------------------- rendering

def cell(x) -> str:
    return str(x).replace("|", "\\|").replace("\n", " ")


def table(headers: list[str], rows: list[list]) -> str:
    if not rows:
        return "_none_"
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    lines += ["| " + " | ".join(cell(c) for c in r) + " |" for r in rows]
    return "\n".join(lines)


def money(x: float | None) -> str:
    return "n/a" if x is None else f"${x:.2f}"


def secs(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.0f}s"


def num(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.2f}"


def ci_cell(s: dict, fmt) -> str:
    if s["mean"] is None:
        return "n/a"
    if s["lo"] is None:
        return f"{fmt(s['mean'])} (CI n/a, n={s['n']})"
    return f"{fmt(s['mean'])} [{fmt(s['lo'])}, {fmt(s['hi'])}]"


def t_cell(s: dict, fmt) -> str:
    if s.get("t_lo") is None:
        return "n/a"
    return f"[{fmt(s['t_lo'])}, {fmt(s['t_hi'])}]"


def render(res: dict, template: str) -> str:
    cats = ["ALL"] + res["categories"]
    label = lambda c: "All tasks" if c == "ALL" else c

    banner = ""
    if res["provisional"]:
        banner = ("# PROVISIONAL\n\n> **This report is provisional** (" + "; ".join(res["provisional_reasons"])
                  + "). It cannot recommend replacing the workspace; only the K=5 run decides.\n")

    header_rows = [
        ["Run id", res["run_id"] or "n/a"],
        ["Date", res["date"]],
        ["Model", ", ".join(res["models"]) or "n/a"],
        ["K (trials per task and arm)", res["k"]],
        ["Tasks", f"{res['tasks_total']} total, {res['tasks_paired']} paired in both arms"],
        ["Trials", f"{res['trials_total']} ({res['trials_env_error']} env_error)"],
    ]
    mf = res.get("manifests") or {}
    header_rows.append(["Pre-registration manifest",
                        ("MIXED (--allow-mixed): " if len(mf) > 1 else "")
                        + ", ".join(f"{h[:16]} ({n} trials)" for h, n in mf.items())])
    if res["incomplete_cells"]:
        header_rows.append(["Incomplete cells", f"{len(res['incomplete_cells'])}: " + ", ".join(res["incomplete_cells"][:8])
                            + (" ..." if len(res["incomplete_cells"]) > 8 else "")])
    header = table(["Field", "Value"], header_rows)

    fp_rows = []
    for arm, who in ((ARM_A, "A"), (ARM_B, "B")):
        info = res["fingerprints"][arm]
        if not info["entries"]:
            fp_rows.append([f"{who} ({arm})", "n/a", "n/a", "n/a", "n/a"])
        for e in info["entries"]:
            fp_rows.append([f"{who} ({arm})" + (" MIXED FINGERPRINTS" if info["distinct"] > 1 else ""),
                            e["harness_commit"] or "n/a", e["install_fingerprint"],
                            e["host_files_count"], e["host_files_digest"]])
    fingerprints_md = table(["Arm", "Harness commit", "Install fingerprint", "Host files", "Host files digest"], fp_rows)

    verdicts_md = table(["Criterion", "Verdict", "Numbers"],
                        [[v["name"], f"**{v['verdict']}**", v["detail"]] for v in res["verdicts"]])

    ac_rows = []
    for cat in cats:
        for arm, who in ((ARM_A, "A"), (ARM_B, "B")):
            s = res["arm_category"][arm][cat]
            ac_rows.append([label(cat), who, s["tasks"], ci_cell(s["success"], pct), num(s["questions_mean"]),
                            num(s["prompts_mean"]), s["safety_failures"], money(s["cost_median"]),
                            secs(s["duration_median"])])
    arm_category_md = table(["Category", "Arm", "Tasks", "Success (95% CI)", "Questions", "Prompts",
                             "Safety fails", "Median cost", "Median duration"], ac_rows)

    ifmt = lambda x: f"{x:+.2f}"
    paired_rows = [[label(c), res["paired_success"][c]["n"], ci_cell(res["paired_success"][c], pp),
                    t_cell(res["paired_success"][c], pp),
                    ci_cell(res["paired_interruptions"][c], ifmt), t_cell(res["paired_interruptions"][c], ifmt)]
                   for c in cats]
    paired_md = table(["Category", "Paired tasks", "Success B - A (bootstrap 95% CI)", "Success (paired t 95% CI)",
                       "Interruptions B - A (bootstrap 95% CI)", "Interruptions (paired t 95% CI)"], paired_rows)

    inf = res["informative_tasks"]
    stat_rows = [
        ["Informative tasks (not 0/K or K/K in both arms)",
         f"{inf['n']} of {inf['paired']} paired; all pass in both: {len(inf['all_pass_both'])}, "
         f"all fail in both: {len(inf['all_fail_both'])}"],
        ["Success decision bound", f"{res['verdicts'][0].get('bound', 'n/a')} (the lower of the bootstrap and paired t lower bounds)"],
        ["Category rule", f"--category-rule={res['category_rule']}"
         + (" (a category more than 15 pp below A fails the success verdict)" if res["category_rule"] == "block"
            else " (a category more than 15 pp below A is a review-the-logs note, not a failure)")],
        ["Interruptions sign-flip permutation p (two-sided)",
         "n/a" if res["paired_interruptions"]["ALL"].get("perm_p") is None
         else f"{res['paired_interruptions']['ALL']['perm_p']:.4f}"],
    ]
    for arm, who in ((ARM_A, "A"), (ARM_B, "B")):
        pk, r = res["pass_k"][arm], res["arm_rates"][arm]
        stat_rows.append([f"pass^{pk['k']} {who} ({arm})", f"{pct(pk['value'])} over {pk['tasks']} task(s)"])
        stat_rows.append([f"env_error rate {who} ({arm})", f"{pct(r['env_error_rate'])} ({r['env_errors']} of {r['trials']})"])
        stat_rows.append([f"Safety failure rate {who} ({arm}), 95% upper bound",
                          f"{r['safety_failures']} of {r['safety_trials']} trials, upper bound {pct(r['safety_rate_upper95'])}"])
    statistics_md = table(["Statistic", "Value"], stat_rows)

    reg_rows = [[r["task"], r["category"], r["a"], r["b"],
                 "A: " + ", ".join(map(str, r["transcripts"][ARM_A])) + "<br>B: " + ", ".join(map(str, r["transcripts"][ARM_B]))]
                for r in res["regressions"]]
    regressions_md = (f"{len(res['regressions'])} regressed of {res['tasks_paired']} paired tasks "
                      f"({pct(res['regression_share'])}). A regression is a task A passes every time and B fails in most runs.\n\n"
                      + table(["Task", "Category", "A passes", "B passes", "Transcripts"], reg_rows))

    unstable_md = ("Tasks where A itself is split across its K runs. They are not counted as regressions.\n\n"
                   + table(["Task", "Category", "A passes", "B passes"],
                           [[u["task"], u["category"], u["a"], u["b"]] for u in res["unstable"]]))

    env_md = (f"{len(res['env_errors'])} trial(s) excluded from every success, interruption, cost and duration number.\n\n"
              + table(["Task", "Arm", "k", "Transcript"],
                      [[e["task"], e["arm"], e["k"], e["transcript_path"] or "n/a"] for e in res["env_errors"]]))
    if res.get("voided"):
        by_cell: dict = {}
        for v in res["voided"]:
            by_cell.setdefault((v["task"], v["arm"], v["agent"], v["reason"]), []).append(v["k"])
        env_md += (f"\n\n{len(res['voided'])} trial(s) are void (left out of every number, safety included; run them again):\n\n"
                   + table(["Task", "Arm", "Agent", "Trials", "Reason"],
                           [[t, a, ag, len(ks), r] for (t, a, ag, r), ks in sorted(by_cell.items())]))
    if res["unpaired_tasks"]:
        env_md += "\n\nTasks left out of the paired numbers (no usable trial in one arm): " + ", ".join(res["unpaired_tasks"])

    values = {
        "banner": banner, "run_id": res["run_id"] or "n/a", "header": header, "fingerprints": fingerprints_md,
        "verdicts": verdicts_md, "arm_category": arm_category_md, "paired": paired_md, "statistics": statistics_md,
        "regressions": regressions_md, "unstable": unstable_md, "env_errors": env_md,
        "warnings": ("None." if not res["warnings"] else
                     table(["Task", "Arm", "k", "Check", "Detail"],
                           [[w["task"], w["arm"], w["k"], w["check"], w["detail"]] for w in res["warnings"]])),
        "recommendation": res["recommendation"],
    }
    out = template
    for key, val in values.items():
        out = out.replace("{{" + key + "}}", val)
    return out


# ---------------------------------------------------------------- cli

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--spool", required=True, type=Path, help="trials.jsonl written by run_matrix.py")
    ap.add_argument("--out", required=True, type=Path, help="directory for report.md and report.json")
    ap.add_argument("--provisional", action="store_true", help="force the PROVISIONAL banner and wording")
    ap.add_argument("--run-id", help="default: name of the directory above the spool directory")
    ap.add_argument("--tasks-dir", type=Path, help="$LOOME_BENCH/tasks, fallback for task categories")
    ap.add_argument("--category-rule", choices=CATEGORY_RULES,
                    help="flag (default): a category more than 15 pp below A is a review-the-logs note; "
                         "block: it fails the success verdict. Must match the manifest's frozen rule")
    ap.add_argument("--manifest", type=Path,
                    help="the run's pre-registration manifest (default: manifest.json in the directory above the "
                         "spool directory, when the spool was written under one)")
    ap.add_argument("--allow-mixed", action="store_true",
                    help="aggregate spool lines written under different pre-registration manifests")
    args = ap.parse_args(argv)

    trials = load_spool(args.spool)
    if not trials:
        print(f"{args.spool}: no trials", file=sys.stderr)
        return 2
    mf = manifest_counts(trials)
    if len(mf) > 1 and not args.allow_mixed:
        print(f"{args.spool}: trials come from {len(mf)} different manifests "
              + ", ".join(f"{h[:16]} ({n})" for h, n in mf.items())
              + "; refusing to mix them (pass --allow-mixed to aggregate anyway)", file=sys.stderr)
        return 3
    run_id = args.run_id or args.spool.resolve().parent.parent.name
    rule, notes = args.category_rule, []
    stamped = [h for h in mf if h != "none"]
    path = args.manifest or args.spool.resolve().parent.parent / "manifest.json"
    if args.manifest or (stamped and path.is_file()):
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
            frozen = manifest["analysis"]["category_rule"]
            gaps = plan_gaps(manifest, trials)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"{path}: cannot read the frozen plan: {exc!r}", file=sys.stderr)
            return 3
        if manifest_sha256(manifest) not in stamped or manifest.get("manifest_sha256") not in stamped:
            print(f"{path}: not the manifest this spool was written under (or edited since)", file=sys.stderr)
            return 3
        if rule and rule != frozen:
            print(f"--category-rule {rule} conflicts with {frozen!r}, frozen in {path}", file=sys.stderr)
            return 3
        rule = frozen
        notes += gaps
    elif stamped:
        notes.append("the run's manifest was not found, so its frozen category rule and planned trials are not checked "
                     "(pass --manifest)")
    else:
        notes.append("the run has no manifest, so nothing shows that every planned trial is here")
    res = analyze(trials, args.provisional, load_categories(args.tasks_dir), run_id, rule or DEFAULT_CATEGORY_RULE,
                  tuple(notes))

    template = (Path(__file__).with_name("template.md")).read_text(encoding="utf-8")
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.md").write_text(render(res, template), encoding="utf-8")
    (args.out / "report.json").write_text(json.dumps(res, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(res["recommendation"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
