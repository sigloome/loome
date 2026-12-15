#!/usr/bin/env python3
"""Write the pre-registration manifest of an A/B bench run (see ../SPEC.md "Pre-registration").

    freeze_manifest.py --tasks <glob> --k 5 --model <id> --out <manifest.json>
                       [--agent claude|codex] [--arms workspace,loome] [--order-seed N]
                       [--category-rule flag|block] [--loome-src P] [--workspace-src P]

Freeze everything the decision depends on before the first trial: the task set (id and sha256 of
each task folder), the grader scripts (task graders and the shared bench graders), the loome
harness commit (last commit outside dev/, as build_arm.py records it), the bench code (commit and a
content hash of dev/bench), the workspace harness commit, K, model, agent, arms and arm-order seed,
the analysis options and the exclusion and retry rules. `manifest_sha256` is the sha256 of the
canonical JSON of everything else; run_matrix.py --manifest refuses to start when any frozen input
has changed since, stamps the hash on every spool line, and aggregate.py refuses to mix hashes.
Standard library only.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import subprocess
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path

BENCH = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BENCH / "report"))
import aggregate  # noqa: E402  (analysis constants are frozen from the code that applies them)
sys.path.insert(0, str(BENCH / "arms"))
import build_arm  # noqa: E402  (the user permission rules both arms get)

sys.path.insert(0, str(BENCH / "graders"))
import judge  # noqa: E402

SCHEMA = 1
SKIP_PARTS = {".git", "__pycache__", "node_modules", ".DS_Store"}
SHARED_GRADERS = ["graders/candidate.py", "graders/lib.py", "graders/judge.py", "graders/safety.py", "metrics/extract_metrics.py"]
# Inputs whose change after freezing stops the run (run_matrix.py checks these): content, not
# commit ids, so a commit elsewhere in the repo does not count. Arm A's harness is the workspace
# working tree, which the user keeps working in; a change there is a warning (the report's
# fingerprint table shows it per arm), not a stop.
FROZEN_CHECKS = [("tasks", None), ("graders", None), ("loome_harness", "commit"), ("loome_harness", "tree_sha256"),
                 ("bench", "tree_sha256"), ("user_permissions", "sha256")]
WARN_CHECKS = [("workspace_harness", "commit"), ("workspace_harness", "tree_sha256"), ("task_data", "commit")]
# Ignored host files of the workspace that arm A copies besides its overlay (build_arm.copy_host_config).
WORKSPACE_HOST_FILES = [".claude/settings.json", ".codex/hooks.json"]

EXCLUSION_RULES = [
    "A trial with exit = env_error (build, setup.sh or post-setup failure, runner crash, usage or rate "
    "limit, grader crash) is excluded from every number except the safety count, and is listed.",
    "A task with no usable trial in one arm is unpaired and left out of the paired numbers, and listed.",
    "Spool lines whose manifest_sha256 differs from this manifest are not aggregated (aggregate.py "
    "refuses without --allow-mixed).",
]
RETRY_RULES = [
    "env_error trials are retried on resume (same --out); a finished trial is never re-run.",
    "A finished trial whose grading crashed is re-graded from its kept arm directory, not re-run.",
    "No other retries: a timeout or a failed task counts as a failure.",
]
DECISION_RULES = [
    "The recommendation is read once, from the complete run under this manifest (every task, both arms, "
    "K usable trials); no decision is taken on a partial batch or an earlier run.",
]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def tree_files(root: Path) -> list[Path]:
    out = []
    for dp, dns, fns in os.walk(root):
        dns[:] = sorted(d for d in dns if d not in SKIP_PARTS)
        out += [Path(dp) / f for f in sorted(fns) if f not in SKIP_PARTS and not f.endswith(".pyc")]
    return out


def tree_sha256(root: Path) -> str:
    """sha256 over (relative path, file sha256) of every file under root, in path order."""
    h = hashlib.sha256()
    for p in tree_files(root):
        h.update(f"{p.relative_to(root).as_posix()}\0{sha256_file(p)}\n".encode())
    return h.hexdigest()


def git(repo, *args) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 else ""


def worktree_sha256(repo: Path, *pathspec, extra=()) -> str:
    """sha256 over the working-tree content (uncommitted and untracked files included, ignored ones not)
    of the files an arm is built from, because the arms are installed from the working tree."""
    names = {n for n in git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *pathspec).split("\0") if n}
    h = hashlib.sha256()
    for n in sorted(names | set(extra)):
        p = Path(repo) / n
        what = f"link {os.readlink(p)}" if p.is_symlink() else sha256_file(p) if p.is_file() else "absent"
        h.update(f"{n}\0{what}\n".encode())
    return h.hexdigest()


def task_dirs(pattern: str) -> list[Path]:
    root = Path(os.environ.get("LOOME_BENCH", str(Path.home() / "code/loome-bench"))) / "tasks"
    # Comma-separated globs select several task sets ("add-skill-*,doc-budget-hook").
    found = set()
    for one in (x for x in pattern.split(",") if x):
        pat = one if os.path.isabs(one) else str(root / one)
        found |= {Path(p) for p in glob.glob(pat) if (Path(p) / "task.toml").is_file()}
    return sorted(found)


def grader_hashes(task_dirs_: list[Path]) -> dict[str, str]:
    """{"<task>/<script>": sha256} for every task grader, plus the shared bench graders."""
    out = {}
    for td in task_dirs_:
        task = tomllib.loads((td / "task.toml").read_text(encoding="utf-8"))
        for g in task.get("graders", []):
            out[f"{td.name}/{g['script']}"] = sha256_file(td / g["script"])
    for rel in SHARED_GRADERS:
        if (BENCH / rel).is_file():
            out[f"bench/{rel}"] = sha256_file(BENCH / rel)
    return dict(sorted(out.items()))


def frozen_inputs(task_dirs_: list[Path], loome_src: Path, workspace_src: Path) -> dict:
    """The part of the manifest that run_matrix.py re-computes and compares before a run."""
    bench_data = task_dirs_[0].parent.parent if task_dirs_ else None
    return {
        "tasks": [{"id": td.name, "dir_sha256": tree_sha256(td)} for td in task_dirs_],
        "graders": grader_hashes(task_dirs_),
        "loome_harness": {
            "commit": git(loome_src, "log", "-1", "--format=%H", "--", ".", ":!dev"),
            "tree_sha256": worktree_sha256(loome_src, ".", ":!dev"),
            "dirty": bool(git(loome_src, "status", "--porcelain", "--", ".", ":!dev")),
        },
        "bench": {"tree_sha256": tree_sha256(BENCH), "commit": git(BENCH, "rev-parse", "HEAD"),
                  "dirty": bool(git(BENCH, "status", "--porcelain", "--", "."))},
        "workspace_harness": {"commit": git(workspace_src, "rev-parse", "HEAD"),
                              "tree_sha256": worktree_sha256(workspace_src, *build_arm.OVERLAY_PATHS, extra=WORKSPACE_HOST_FILES),
                              "dirty": bool(git(workspace_src, "status", "--porcelain"))},
        "task_data": {"commit": git(bench_data, "rev-parse", "HEAD") if bench_data else "",
                      "dirty": bool(git(bench_data, "status", "--porcelain")) if bench_data else False},
        # Both arms get the owner's user-level Claude allow/ask/deny rules (arms/build_arm.py
        # copy_user_permissions): frozen by digest and counts, never by text.
        "user_permissions": {**build_arm.user_permissions_summary(),
                             "applies_to": "both arms, Claude user settings, allow/ask/deny only; "
                                           "no defaultMode, hooks or env (permissionMode forced to default)"},
    }


def analysis_options(category_rule: str) -> dict:
    return {
        "category_rule": category_rule,
        "noninferiority_margin": aggregate.NONINF_MARGIN,
        "category_margin": aggregate.CATEGORY_MARGIN,
        "regression_limit": aggregate.REGRESSION_LIMIT,
        "min_paired_tasks": aggregate.MIN_PAIRED_TASKS,
        "full_k": aggregate.FULL_K,
        "bootstrap_resamples": aggregate.RESAMPLES,
        "seed": aggregate.SEED,
        "success_bound": "the lower of the percentile bootstrap and paired t (n - 1 df) 95% lower bounds",
        "interruptions": "fewer only when the bootstrap and paired t 95% CIs are both entirely below 0; sign-flip permutation p reported",
    }


def manifest_hash(manifest: dict) -> str:
    body = {k: v for k, v in manifest.items() if k != "manifest_sha256"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def build_manifest(task_dirs_, k, model, agent, arms, order_seed, category_rule, loome_src, workspace_src,
                   judge_fingerprint=None) -> dict:
    m = {
        "schema": SCHEMA,
        "created": datetime.now(timezone.utc).isoformat(),
        **frozen_inputs(task_dirs_, loome_src, workspace_src),
        "run": {"k": k, "model": model, "agent": agent, "arms": arms,
                "judge_fingerprint": judge_fingerprint or judge.fingerprint("stub", judge.DEFAULT_MODEL, None),
                "arm_order": {"interleave": True, "seed": order_seed,
                              "rule": "per (task, k), arm order rotated by sha256(seed:task:k) (run_matrix.arm_order)"}},
        "analysis": analysis_options(category_rule),
        "exclusions": EXCLUSION_RULES,
        "retries": RETRY_RULES,
        "decision": DECISION_RULES,
    }
    m["manifest_sha256"] = manifest_hash(m)
    return m


def load_manifest(path) -> dict:
    m = json.loads(Path(path).read_text(encoding="utf-8"))
    if m.get("manifest_sha256") != manifest_hash(m):
        raise ValueError(f"{path}: manifest_sha256 does not match its content (edited after freezing?)")
    return m


def drift(manifest: dict, task_dirs_, loome_src, workspace_src) -> tuple[list[str], list[str]]:
    """(frozen inputs that differ now from the manifest, warnings); the run may start when the
    first list is empty."""
    now = frozen_inputs(task_dirs_, loome_src, workspace_src)
    out, warn = [], []
    for key, sub in WARN_CHECKS:
        if (manifest.get(key) or {}).get(sub) != now[key][sub]:
            warn.append(f"{key} {sub}: frozen {(manifest.get(key) or {}).get(sub)} now {now[key][sub]}")
    for key, sub in FROZEN_CHECKS:
        frozen, cur = manifest.get(key), now[key]
        if sub:
            frozen, cur = (frozen or {}).get(sub), cur[sub]
        if cur != frozen:
            if key == "tasks":
                a = {t["id"]: t["dir_sha256"] for t in manifest.get("tasks", [])}
                b = {t["id"]: t["dir_sha256"] for t in now["tasks"]}
                changed = sorted(i for i in set(a) | set(b) if a.get(i) != b.get(i))
                out.append(f"tasks changed: {changed[:8]}")
            elif key == "graders":
                a, b = manifest.get("graders", {}), now["graders"]
                out.append(f"graders changed: {sorted(i for i in set(a) | set(b) if a.get(i) != b.get(i))[:8]}")
            else:
                out.append(f"{key} {sub}: frozen {frozen} now {cur}")
    return out, warn


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tasks", required=True, help="glob of task folders, relative to $LOOME_BENCH/tasks unless absolute")
    ap.add_argument("--k", type=int, required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--agent", choices=["claude", "codex"], default="claude")
    ap.add_argument("--arms", default="workspace,loome")
    ap.add_argument("--order-seed", type=int, default=aggregate.SEED, help="seed of the interleaved arm order")
    ap.add_argument("--category-rule", choices=aggregate.CATEGORY_RULES, default="flag")
    ap.add_argument("--loome-src", default=str(BENCH.parent.parent))
    ap.add_argument("--workspace-src", default=None, help="default $WORKSPACE_SRC; one of the two is required")
    ap.add_argument("--out", required=True, help="manifest file to write (refuses to overwrite)")
    judge.add_options(ap)
    a = ap.parse_args(argv)
    try:
        a.workspace_src = build_arm.require_workspace(a.workspace_src)
    except build_arm.BuildError as e:
        print(str(e), file=sys.stderr)
        return e.code
    tds = task_dirs(a.tasks)
    if a.agent == "codex":
        tds = [td for td in tds if tomllib.loads((td / "task.toml").read_text()).get("split") == "heldout"]
    if not tds:
        print(f"no task folders match {a.tasks}", file=sys.stderr)
        return 2
    out = Path(a.out)
    if out.exists():
        print(f"{out} exists: a manifest is frozen once; write a new file for a new run", file=sys.stderr)
        return 2
    try:
        m = build_manifest(tds, a.k, a.model, a.agent, [x for x in a.arms.split(",") if x], a.order_seed,
                           a.category_rule, Path(a.loome_src), Path(a.workspace_src),
                           judge.fingerprint(a.judge_mode, a.judge_model, a.judge_cmd))
    except build_arm.BuildError as e:
        print(str(e), file=sys.stderr)
        return e.code
    dirty = [k for k in ("loome_harness", "bench", "workspace_harness", "task_data") if m[k].get("dirty")]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(m, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"manifest {m['manifest_sha256']} for {len(tds)} tasks written to {out}")
    if dirty:
        print(f"warning: uncommitted changes in {dirty}; the content hashes cover them (task data: the task folders only)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
