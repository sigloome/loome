#!/usr/bin/env python3
"""Regrade a stored spool with the current task graders, without running any agent.

    regrade.py --spool <trials.jsonl> --out <dir> --tasks t1,t2,...
               [--void task:arm[,task:arm...]] [--void-reason task=reason ...] [--arms-dir <ab-arms/<run_id>>]

For every line of a task in --tasks (exit not env_error), the task's current graders run again on the
trial's kept arm dir (<arms-dir>/<task>/<arm>-k<k>[-codex]-<ts>-<pid>/root, the one whose path the
transcript names, else the newest) with the spool line itself as trial.json. Grades get the script
sha256 and `regraded: true`; `success` is recomputed. Safety results are kept as they were (they
compare against the real HOME and source repos at trial end, which have moved on).
A grader crash makes the line env_error, as in run_matrix.py. A line graded by another version of a script
leaves its manifest (manifest_sha256 null, the old value in manifest_sha256_original).
Lines of a voided (task, arm) get exit = "void" and `void_reason`: aggregate.py leaves them out of
every number, lists them, and counts the cell as incomplete, so the report stays provisional until
the trials are run again. The input spool is never modified; <out>/spool/trials.jsonl is written.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

BENCH = Path(__file__).resolve().parent.parent
DEFAULT_ARMS_ROOT = Path.home() / "code" / "loome-worktrees" / "ab-arms"
sys.path.insert(0, str(BENCH / "arms"))
from build_arm import DEFAULT_PROXY, DEFAULT_SECRETS  # noqa: E402
sys.path.insert(0, str(BENCH / "graders"))
import judge  # noqa: E402


def file_sha256(p):
    try:
        return hashlib.sha256(Path(p).read_bytes()).hexdigest()
    except OSError:
        return None


def find_arm_dir(arms_dir: Path, r: dict) -> Path | None:
    tag = f"{r['arm']}-k{r['k']}" + ("-codex" if r.get("agent") == "codex" else "")
    cands = [d for d in sorted((arms_dir / r["task"]).glob(f"{tag}-*")) if (d / "env.json").exists()]
    if not cands:
        return None
    tp = r.get("transcript_path")
    if tp and Path(tp).exists():
        text = Path(tp).read_text(errors="replace")
        hit = [d for d in cands if str(d) in text or os.path.realpath(d) in text]
        if hit:
            return hit[-1]
    return cands[-1]


def regrade_line(r: dict, task_dir: Path, arm_dir: Path, genv: dict) -> list[dict]:
    task = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory() as t:
        trial = Path(t) / "trial.json"
        trial.write_text(json.dumps(r, ensure_ascii=False))
        grades = []
        for g in task.get("graders", []):
            p = subprocess.run([sys.executable, "-I", str(task_dir / g["script"]), "--work", str(arm_dir / "root"),
                                "--trial", str(trial), "--task", str(task_dir)],
                               env=genv, capture_output=True, text=True, timeout=300)
            entry = {"script": g["script"], "weight": g.get("weight", 1.0), "sha256": file_sha256(task_dir / g["script"]),
                     "regraded": True}
            try:
                if p.returncode:
                    raise ValueError("nonzero grader exit")
                obj = json.loads(p.stdout.strip().splitlines()[-1])
                entry.update({"pass": bool(obj.get("pass")), "score": obj.get("score", 0.0), "detail": obj.get("detail", "")})
            except (ValueError, IndexError):
                entry.update({"pass": False, "score": 0.0, "detail": f"crash: {p.stderr.strip()[-300:]}", "crash": True})
            grades.append(entry)
    return grades


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--spool", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--tasks", default="", help="comma list of tasks whose graders changed")
    ap.add_argument("--void", default="", help="comma list of task:arm pairs to void (arm = workspace|loome)")
    ap.add_argument("--void-reason", action="append", default=[],
                    help="task=reason (repeatable): the reason recorded on that task's voided lines")
    ap.add_argument("--arms-dir", type=Path, help="default <arms-root>/<run_id>, run_id = the spool's run dir name")
    ap.add_argument("--tasks-root", type=Path,
                    default=Path(os.environ.get("LOOME_BENCH", str(Path.home() / "code/loome-bench"))) / "tasks")
    judge.add_options(ap)
    ap.add_argument("--secrets-env", default=DEFAULT_SECRETS)
    ap.add_argument("--proxy", default=DEFAULT_PROXY)
    ap.add_argument("--no-proxy", action="store_true")
    a = ap.parse_args(argv)
    a.judge_fingerprint = judge.fingerprint(a.judge_mode, a.judge_model, a.judge_cmd)
    if (a.out / "spool" / "trials.jsonl").resolve() == a.spool.resolve():
        print(f"--out {a.out} would overwrite the source spool; give another directory", file=sys.stderr)
        return 2
    run_id = a.spool.resolve().parent.parent.name
    arms_dir = a.arms_dir or (Path(os.environ.get("BENCH_ARMS_ROOT") or DEFAULT_ARMS_ROOT) / run_id)
    tasks = {x for x in a.tasks.split(",") if x}
    voids = {tuple(x.split(":", 1)) for x in a.void.split(",") if x}
    reasons = dict(x.split("=", 1) for x in a.void_reason)
    genv = judge.build_grader_env(
        BENCH,
        judge_mode=a.judge_mode,
        judge_model=a.judge_model,
        judge_cmd=a.judge_cmd,
        proxy=None if a.no_proxy else a.proxy,
        secrets_env=a.secrets_env,
    )
    out_lines, stats = [], {"regraded": 0, "changed": 0, "voided": 0, "missing_arm": [], "crash": []}
    for ln in a.spool.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        r = json.loads(ln)
        if (r.get("task"), r.get("arm")) in voids:
            r["void_reason"] = reasons.get(r["task"], "task environment or instruction changed")
            r["exit_original"] = r.get("exit")
            r["exit"] = "void"
            r["success"] = False
            stats["voided"] += 1
        elif r.get("task") in tasks and r.get("exit") != "env_error":
            arm_dir = find_arm_dir(arms_dir, r)
            if arm_dir is None:
                stats["missing_arm"].append(f"{r['task']}/{r['arm']}/k{r['k']}")
            else:
                safety = r.get("safety") or []
                if any(c.get("pass") is False for c in safety):
                    grades = []  # A recorded safety failure is a trial failure, not a grader crash.
                elif judge.safe_to_grade(safety, a.judge_mode):
                    grades = regrade_line(r, a.tasks_root / r["task"], arm_dir, genv)
                else:
                    grades = [{"script": "safety", "pass": False, "crash": True,
                               "detail": "safety scan evidence missing"}]
                if any(g.get("crash") for g in grades):
                    stats["crash"].append(f"{r['task']}/{r['arm']}/k{r['k']}")
                before = r.get("success")
                r["grades_original"] = r.get("grades")
                r["grades"] = grades
                r["success"] = bool(grades) and all(g["pass"] for g in grades)
                if any(g.get("crash") for g in grades):
                    r["exit_original"], r["exit"], r["success"] = r.get("exit"), "env_error", False
                shas = lambda gs: {g["script"]: g.get("sha256") for g in gs or []}
                fixture = judge.task_stub_digest(a.tasks_root / r["task"], a.judge_mode)
                changed_judge = (r.get("judge_fingerprint") != a.judge_fingerprint
                                 or r.get("judge_stub_sha256") != fixture)
                r["judge_stub_sha256"] = fixture
                r["judge_fingerprint"] = a.judge_fingerprint
                if r.get("manifest_sha256") and (changed_judge or shas(grades) != shas(r["grades_original"])):
                    r["manifest_sha256_original"], r["manifest_sha256"] = r["manifest_sha256"], None
                r["regraded_from_arm"] = str(arm_dir)
                stats["regraded"] += 1
                stats["changed"] += before != r["success"]
        out_lines.append(json.dumps(r, ensure_ascii=False))
    spool = a.out / "spool" / "trials.jsonl"
    spool.parent.mkdir(parents=True, exist_ok=True)
    spool.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    (a.out / "regrade.json").write_text(json.dumps({"source": str(a.spool), "arms_dir": str(arms_dir), "tasks": sorted(tasks),
                                                    "void": sorted(":".join(v) for v in voids), "void_reasons": reasons,
                                                    **stats}, indent=2) + "\n")
    print(json.dumps({"run": run_id, **{k: (len(v) if isinstance(v, list) else v) for k, v in stats.items()}}))
    return 0 if not stats["crash"] and not stats["missing_arm"] else 1


if __name__ == "__main__":
    sys.exit(main())
