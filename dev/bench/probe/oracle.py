#!/usr/bin/env python3
"""Per-arm grader oracle for the A/B bench: no agent runs, no quota.

    oracle.py [--tasks <glob>] [--arms workspace,loome] [--repeat N] [--out <dir>] [--report <json>]
              [--workspace-src P] [--loome-src P] [--code-root P] [--no-post-setup]

graders/test_graders.py checks the gold answers in a generic work dir. This check runs them in
the real arms, in the order run_matrix.py uses, so it also catches setup-order bugs (an arm that
derives state from its checkout before the task's setup.sh changed it; intake-flow-02 before the
post-setup import). For every task and every arm:

  1. noop build    build_arm.py -> task setup.sh -> build_arm.py --post-setup
     derived_state_fresh   the arm's derived state (build_arm.py --state) does not change when
                           its `rederive = true` build steps run again (--rederive). An arm with
                           no [oracle] state passes with "no derived state".
     noop_fails            the untouched post-setup state fails at least one grader, unless the
                           task's gold/test.toml sets noop_should_fail = false
  2. ref build     same build, then gold/ref applied (graders/test_graders.apply_case)
     ref_passes            every grader passes
  3. --repeat N    N - 1 more ref builds; ref_stable flags a grader whose result changes (flaky)

A grader crash is a FAIL. --no-post-setup skips step 3 of each build (it reproduces the old
order, for tests). Builds go under --out (default a temp dir; the arms are deleted at the end
unless --keep; an --out dir is never deleted). Graders and builds run like run_matrix.py (same env, same argv).

Run time on this machine (2026-11-30): arm A builds in about 1.5 s, arm B in about 4.5 s (loome
install, migrate config, data init and import, restore, fingerprint); with graders a task takes
about 15 s for both arms at --repeat 1 and the 24 tasks take about 6 minutes.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
BENCH = HERE.parent
sys.path.insert(0, str(BENCH / "graders"))
import test_graders  # noqa: E402  (apply_case: the same gold mechanics as the generic smoke test)

BUILD = BENCH / "arms" / "build_arm.py"
PASS, FAIL = "PASS", "FAIL"


def run(argv, **kw):
    return subprocess.run(argv, capture_output=True, text=True, **kw)


class Oracle:
    def __init__(self, workspace_src, loome_src, code_root=None, arm_configs=None, post_setup=True,
                 env=None):
        self.workspace_src, self.loome_src, self.code_root = str(workspace_src), str(loome_src), code_root
        self.arm_configs = arm_configs or {}
        self.post_setup = post_setup
        # Grader env, as run_matrix.py passes it (real HOME, bench code on LOOME_BENCH_CODE).
        self.genv = env or {"PATH": os.environ.get("PATH", ""), "LOOME_BENCH_CODE": str(BENCH),
                            "HOME": str(Path.home()), "TMPDIR": os.environ.get("TMPDIR", "/tmp")}

    def build_argv(self, arm, task_dir, out):
        argv = [sys.executable, str(BUILD), "--arm", arm, "--task", str(task_dir), "--out", str(out),
                "--workspace-src", self.workspace_src, "--loome-src", self.loome_src,
                "--no-proxy", "--codex-auth", "none"]
        if self.code_root:
            argv += ["--code-root", str(self.code_root)]
        if arm in self.arm_configs:
            argv += ["--arm-config", str(self.arm_configs[arm])]
        return argv

    def prepare(self, arm, task_dir, out):
        """Build, run setup.sh, post-setup. Returns (env.json dict, None) or (None, error)."""
        b = self.build_argv(arm, task_dir, out)
        p = run(b)
        if p.returncode != 0:
            return None, f"build failed ({p.returncode}): {p.stderr.strip()[-400:]}"
        env = json.loads((out / "env.json").read_text())
        setup = task_dir / "setup.sh"
        if setup.exists():
            senv = {**env["env"], "LOOME_BENCH_CODE": str(BENCH), "TMPDIR": os.environ.get("TMPDIR", "/tmp")}
            sp = run(["sh", str(setup)], cwd=env["cwd"], env=senv)
            if sp.returncode != 0:
                return None, f"setup.sh failed ({sp.returncode}): {sp.stderr.strip()[-400:]}"
        if self.post_setup:
            pp = run(b + ["--post-setup"])
            if pp.returncode != 0:
                return None, f"post-setup failed ({pp.returncode}): {pp.stderr.strip()[-400:]}"
        return env, None

    def state(self, arm, task_dir, out):
        p = run(self.build_argv(arm, task_dir, out) + ["--state"])
        if p.returncode != 0:
            raise RuntimeError(f"--state failed: {p.stderr.strip()[-300:]}")
        return json.loads(p.stdout.strip().splitlines()[-1])

    def freshness(self, arm, task_dir, out):
        before = self.state(arm, task_dir, out)
        if before["digest"] is None:
            return True, "no derived state outside the checkout"
        p = run(self.build_argv(arm, task_dir, out) + ["--rederive"])
        if p.returncode != 0:
            return False, f"--rederive failed: {p.stderr.strip()[-300:]}"
        after = self.state(arm, task_dir, out)
        if after["digest"] == before["digest"]:
            return True, f"derived state unchanged by its rederive steps ({before['lines']} lines)"
        return False, (f"derived state is stale: running the rederive steps again after setup.sh changed it "
                       f"({before['lines']} -> {after['lines']} lines); the arm derived it before the task's "
                       "setup.sh ran (missing or skipped [[post_setup]] step)")

    def grade(self, task_dir, task, out, case_dir):
        """Apply a gold case (None = no-op) and run every task grader. [(script, pass, detail)]."""
        scratch = out / "oracle"
        scratch.mkdir(exist_ok=True)
        root = out / "root"
        trial = test_graders.apply_case(case_dir, root, scratch, task["id"])
        res = []
        for g in task.get("graders", []):
            p = run([sys.executable, "-I", str(task_dir / g["script"]), "--work", str(root), "--trial", str(trial),
                     "--task", str(task_dir)], env=self.genv, timeout=300)
            try:
                obj = json.loads(p.stdout.strip().splitlines()[-1])
                res.append((g["script"], bool(obj.get("pass")), str(obj.get("detail", ""))[:300]))
            except (ValueError, IndexError):
                res.append((g["script"], None, f"crash rc={p.returncode}: {(p.stderr or p.stdout).strip()[-300:]}"))
        return res

    def check(self, task_dir, arm, work, repeat=1):
        """Checks for one task and arm: [{check, status, detail}]."""
        task_dir = Path(task_dir)
        task = tomllib.loads((task_dir / "task.toml").read_text())
        cfg = {}
        if (task_dir / "gold" / "test.toml").exists():
            cfg = tomllib.loads((task_dir / "gold" / "test.toml").read_text())
        rows = []

        def add(check, ok, detail):
            rows.append({"check": check, "status": PASS if ok else FAIL, "detail": detail})

        noop_dir = work / "noop"
        env, err = self.prepare(arm, task_dir, noop_dir)
        if err:
            add("build", False, err)
            return rows
        try:
            ok, detail = self.freshness(arm, task_dir, noop_dir)
        except RuntimeError as e:
            ok, detail = False, str(e)
        add("derived_state_fresh", ok, detail)
        noop = self.grade(task_dir, task, noop_dir, None)
        crashed = [s for s, p, _ in noop if p is None]
        if not cfg.get("noop_should_fail", True):
            add("noop_fails", not crashed, "skipped: gold/test.toml noop_should_fail = false"
                + (f"; crashed: {crashed}" if crashed else ""))
        else:
            failing = [s for s, p, _ in noop if p is False]
            add("noop_fails", bool(failing) and not crashed,
                f"crashed: {[(s, d) for s, p, d in noop if p is None]}" if crashed
                else (f"untouched state fails {failing}" if failing else
                      "every grader passes on the untouched post-setup state (grader cannot tell)"))

        ref_dir = task_dir / "gold" / "ref"
        runs = []
        for i in range(max(1, repeat)):
            out = work / f"ref-{i}"
            _, err = self.prepare(arm, task_dir, out)
            if err:
                add("build", False, f"ref build {i}: {err}")
                return rows
            runs.append(self.grade(task_dir, task, out, ref_dir if ref_dir.is_dir() else None))
        first = runs[0]
        bad = [(s, d) for s, p, d in first if p is not True]
        add("ref_passes", bool(first) and not bad,
            f"{len(first)} grader(s) pass on gold/ref" if first and not bad else f"not passing: {bad or 'no graders'}")
        if repeat > 1:
            flaky = sorted({s for r in runs for (s, p, _), (_, p0, _) in zip(r, first) if p != p0})
            add("ref_stable", not flaky, f"same result in {repeat} builds" if not flaky else f"flaky: {flaky}")
        return rows


def task_dirs(pattern):
    tasks_root = Path(os.environ.get("LOOME_BENCH", str(Path.home() / "code/loome-bench"))) / "tasks"
    pat = pattern if os.path.isabs(pattern) else str(tasks_root / pattern)
    return sorted(Path(p) for p in glob.glob(pat) if (Path(p) / "task.toml").is_file())


def run_all(oracle, tasks, arms, out_root, repeat=1, cleanup=False, log=None):
    """[{task, arm, seconds, checks}] for every task and arm. `cleanup` deletes each task's builds
    afterwards; only for a temp out_root (the bench never deletes outside temp dirs)."""
    results = []
    for td in tasks:
        for arm in arms:
            work = Path(tempfile.mkdtemp(prefix=f"{td.name}-{arm}-", dir=out_root))
            t0 = time.time()
            try:
                rows = oracle.check(td, arm, work, repeat)
            except Exception as e:  # report and go on with the other tasks
                rows = [{"check": "oracle", "status": FAIL, "detail": f"crashed: {type(e).__name__}: {e}"}]
            results.append({"task": td.name, "arm": arm, "seconds": round(time.time() - t0, 1), "checks": rows})
            if log:
                bad = [r["check"] for r in rows if r["status"] != PASS]
                log(f"[{td.name} {arm}] {'ok' if not bad else 'FAIL ' + ','.join(bad)} ({results[-1]['seconds']}s)")
            if cleanup:
                shutil.rmtree(work, ignore_errors=True)  # temp dir under a temp out_root, built by this run
    return results


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tasks", default="*", help="glob of task folders, relative to $LOOME_BENCH/tasks unless absolute")
    ap.add_argument("--arms", default="workspace,loome")
    ap.add_argument("--repeat", type=int, default=1, help="ref builds per task and arm (3 flags flaky graders)")
    ap.add_argument("--out", help="parent of the oracle arm builds, kept afterwards (default: a fresh temp dir, "
                                  "deleted afterwards unless --keep)")
    ap.add_argument("--keep", action="store_true", help="keep the built arms of the default temp dir")
    ap.add_argument("--report", help="write the results as JSON")
    ap.add_argument("--workspace-src", default=os.environ.get("WORKSPACE_SRC", str(Path.home() / "code/workspace")))
    ap.add_argument("--loome-src", default=str(BENCH.parent.parent))
    ap.add_argument("--code-root", default=None)
    ap.add_argument("--no-post-setup", action="store_true", help="skip post-setup (reproduces the old build order)")
    a = ap.parse_args(argv)
    tasks = task_dirs(a.tasks)
    if not tasks:
        print(f"no task folders match {a.tasks}", file=sys.stderr)
        return 2
    out_root = Path(a.out) if a.out else Path(tempfile.mkdtemp(prefix="loome-oracle-"))
    out_root.mkdir(parents=True, exist_ok=True)
    oracle = Oracle(a.workspace_src, a.loome_src, a.code_root, post_setup=not a.no_post_setup)
    cleanup = not a.keep and not a.out
    results = run_all(oracle, tasks, [x for x in a.arms.split(",") if x], out_root, a.repeat, cleanup,
                      log=lambda m: print(m, flush=True))
    failed = [(r["task"], r["arm"], c["check"], c["detail"]) for r in results for c in r["checks"] if c["status"] != PASS]
    print(f"\n{len(results)} task-arm pairs, {len(failed)} failing check(s)")
    for f in failed:
        print(f"  {f[0]} {f[1]} {f[2]}: {f[3]}")
    if a.report:
        Path(a.report).write_text(json.dumps({"results": results, "pass": not failed}, indent=2, ensure_ascii=False) + "\n")
    if cleanup:
        shutil.rmtree(out_root, ignore_errors=True)
    else:
        print(f"arms kept under {out_root}")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
