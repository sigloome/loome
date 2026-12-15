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
     live_inputs           WARN when the builder put files into a checkout that come neither from
                           the pinned repos, the task's setup.sh nor the harness (for example the
                           live workspace intake queue the former copy_intake step copied)
     ref_not_preapplied    the untouched state does not already contain gold/ref's changes (a file
                           the reference adds, or its new content); catches a harness overlay that
                           ships the task's answer (add-skill-with-budget in arm A)
     noop_fails            the untouched post-setup state fails at least one grader, unless the
                           task's gold/test.toml sets noop_should_fail = false
  2. ref build     same build, then gold/ref applied (graders/test_graders.apply_case)
     ref_passes            every grader passes
  3. --repeat N    N - 1 more ref builds; ref_stable flags a grader whose result changes (flaky)

A grader crash is a FAIL. --no-post-setup skips step 3 of each build (it reproduces the old
order, for tests). Builds go under --out (default a fresh oracle-* dir under $BENCH_ARMS_ROOT,
like preflight's arms: not a temp dir, because both rm guards exempt temp paths and the portability
restore checks then cannot pass). Each task's builds are discarded afterwards (moved to the Trash
with `trash`, deleted only under a temp dir) unless --keep. Graders and builds run like
run_matrix.py (same env, same argv).

Also flagged: live_inputs (WARN), files the builder copied in from outside the pinned repos, the
task data and the harness (the former copy_intake step put the live workspace intake queue into
every arm).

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
sys.path.insert(0, str(BENCH / "arms"))
import test_graders  # noqa: E402  (apply_case: the same gold mechanics as the generic smoke test)

from build_arm import BuildError, require_workspace  # noqa: E402

BUILD = BENCH / "arms" / "build_arm.py"
PASS, FAIL, WARN = "PASS", "FAIL", "WARN"
# Paths a builder writes into a checkout as harness (arm A's working-tree overlay and host config,
# arm B's install output). Anything else it adds that is not in the pinned repos is live input.
HARNESS_PREFIXES = ("AGENTS.md", "CLAUDE.md", "modules/", ".agents/", ".claude/", ".codex/", ".loome/", ".mcp.json")
BASELINE_SUBJECT = "bench fixture"


def git(repo, *args):
    p = run(["git", "-C", str(repo), *args])
    return p.stdout if p.returncode == 0 else ""


def pinned_sha(repo):
    """The checkout's pinned commit: the newest commit not made by the builder or setup.sh."""
    return git(repo, "rev-list", "-1", "--invert-grep", f"--grep=^{BASELINE_SUBJECT}$", "HEAD").strip()


def builder_inputs(root):
    """{repo: (harness paths, other paths)} the builder put into each checkout beyond its pinned
    commit: committed overlay changes plus untracked and ignored files. Run before setup.sh."""
    out = {}
    for repo in sorted(d for d in Path(root).iterdir() if (d / ".git").exists()):
        base = pinned_sha(repo)
        paths = set(git(repo, "diff", "--name-only", base, "HEAD").splitlines()) if base else set()
        paths |= set(git(repo, "ls-files", "--others").splitlines())
        paths = sorted(x for x in paths if x)
        harness = [x for x in paths if x.startswith(HARNESS_PREFIXES)]
        out[repo.name] = (harness, [x for x in paths if x not in harness])
    return out


def preapplied(case_dir, root):
    """Reference changes the untouched arm state already contains: files gold/ref adds that already
    exist, and files whose reference content is already there. Covers solution.toml resets (diff of
    the pinned commit to the reset commit) and overlay/<repo>/ files."""
    hits = []
    if not case_dir or not case_dir.is_dir():
        return hits
    sol = case_dir / "solution.toml"
    if sol.exists():
        for rid, spec in tomllib.loads(sol.read_text()).get("repos", {}).items():
            repo = Path(root) / rid
            base = pinned_sha(repo)
            for ln in git(repo, "diff", "--name-status", "--no-renames", base, spec["reset"]).splitlines():
                status, _, path = ln.partition("\t")
                cur = repo / path
                if status == "A" and (cur.exists() or cur.is_symlink()):
                    hits.append(f"{rid}/{path} (added by ref, already present)")
                elif status == "M" and cur.is_file():
                    want = run(["git", "-C", str(repo), "show", f"{spec['reset']}:{path}"]).stdout
                    if want and cur.read_text(errors="replace") == want:
                        hits.append(f"{rid}/{path} (ref content already present)")
    ov = case_dir / "overlay"
    if ov.is_dir():
        for f in sorted(x for x in ov.rglob("*") if x.is_file()):
            cur = Path(root) / f.relative_to(ov)
            if cur.is_file() and cur.read_bytes() == f.read_bytes():
                hits.append(f"{f.relative_to(ov)} (overlay content already present)")
    return hits


def run(argv, **kw):
    return subprocess.run(argv, capture_output=True, text=True, **kw)


class Oracle:
    def __init__(self, workspace_src, loome_src, code_root=None, arm_configs=None, post_setup=True,
                 env=None, secrets_env=None):
        self.workspace_src, self.loome_src, self.code_root = str(workspace_src), str(loome_src), code_root
        self.arm_configs = arm_configs or {}
        self.post_setup = post_setup
        self.secrets_env = secrets_env
        # Grader env, as run_matrix.py passes it (real HOME, bench code on LOOME_BENCH_CODE).
        # Oracle always runs in offline stub judge mode for zero-quota deterministic checks.
        self.genv = env or {"PATH": os.environ.get("PATH", ""), "LOOME_BENCH_CODE": str(BENCH),
                            "HOME": str(Path.home()), "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
                            "LOOME_BENCH_JUDGE_MODE": "stub"}

    def build_argv(self, arm, task_dir, out):
        argv = [sys.executable, str(BUILD), "--arm", arm, "--task", str(task_dir), "--out", str(out),
                "--workspace-src", self.workspace_src, "--loome-src", self.loome_src,
                "--no-proxy", "--codex-auth", "none"]
        if self.code_root:
            argv += ["--code-root", str(self.code_root)]
        if self.secrets_env:
            argv += ["--secrets-env", str(self.secrets_env)]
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
        # What the builder brought in beyond the pinned repos, recorded before setup.sh adds fixtures.
        (out / "oracle-inputs.json").write_text(json.dumps(builder_inputs(out / "root")))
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
        # Changed: a second run tells a stale state (fixed once re-derived) from steps that are not
        # idempotent (every run changes it again).
        p = run(self.build_argv(arm, task_dir, out) + ["--rederive"])
        again = self.state(arm, task_dir, out) if p.returncode == 0 else after
        if again["digest"] != after["digest"]:
            return False, (f"rederive steps are not idempotent: every run changes the derived state again "
                           f"({before['lines']} -> {after['lines']} -> {again['lines']} lines)")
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

        def add(check, ok, detail, status=None):
            rows.append({"check": check, "status": status or (PASS if ok else FAIL), "detail": detail})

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
        inputs = json.loads((noop_dir / "oracle-inputs.json").read_text())
        live = {r: other for r, (_, other) in inputs.items() if other}
        harness_n = sum(len(h) for h, _ in inputs.values())
        if live:
            shown = "; ".join(f"{r}: {len(v)} file(s), e.g. {v[:3]}" for r, v in live.items())
            add("live_inputs", False, f"the post-setup state depends on files outside the pinned repos and the "
                f"task's setup: {shown} (plus {harness_n} harness file(s))", WARN)
        else:
            add("live_inputs", True, f"only pinned repos, setup.sh and {harness_n} harness file(s)")
        ref_dir = task_dir / "gold" / "ref"
        pre = preapplied(ref_dir, noop_dir / "root")
        add("ref_not_preapplied", not pre,
            "the untouched post-setup state already contains part of gold/ref: " + ", ".join(pre[:5])
            + (f" and {len(pre) - 5} more" if len(pre) > 5 else "") if pre
            else "no gold/ref change is present before the agent runs")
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


TEMP_ROOTS = ["/tmp", "/private/tmp", "/var/folders", "/private/var/folders"]
DEFAULT_ARMS_ROOT = Path.home() / "code" / "loome-worktrees" / "ab-arms"


def is_temp(path):
    p = os.path.realpath(path)
    roots = TEMP_ROOTS + ([os.path.realpath(os.environ["TMPDIR"])] if os.environ.get("TMPDIR") else [])
    return any(p == r or p.startswith(r.rstrip("/") + "/") for r in roots)


def discard(path):
    """Remove one oracle build: deleted under a temp dir, else moved to the Trash with `trash`
    (kept when `trash` is missing). Returns what happened."""
    if is_temp(path):
        shutil.rmtree(path, ignore_errors=True)  # temp dir created by this run
        return "deleted"
    if shutil.which("trash") and run(["trash", str(path)]).returncode == 0:
        return "trashed"
    return "kept"


def task_dirs(pattern):
    tasks_root = Path(os.environ.get("LOOME_BENCH", str(Path.home() / "code/loome-bench"))) / "tasks"
    # Comma-separated globs select several task sets ("add-skill-*,doc-budget-hook").
    found = set()
    for one in (x for x in pattern.split(",") if x):
        pat = one if os.path.isabs(one) else str(tasks_root / one)
        found |= {Path(p) for p in glob.glob(pat) if (Path(p) / "task.toml").is_file()}
    return sorted(found)


def run_all(oracle, tasks, arms, out_root, repeat=1, cleanup=False, log=None):
    """[{task, arm, seconds, checks}] for every task and arm. `cleanup` discards each task's builds
    afterwards (deleted under a temp dir, else moved to the Trash)."""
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
                bad = [r["check"] for r in rows if r["status"] == FAIL]
                warn = [r["check"] for r in rows if r["status"] == WARN]
                log(f"[{td.name} {arm}] {'ok' if not bad else 'FAIL ' + ','.join(bad)}"
                    f"{' WARN ' + ','.join(warn) if warn else ''} ({results[-1]['seconds']}s)")
            if cleanup:
                discard(work)
    return results


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tasks", default="*", help="glob of task folders, relative to $LOOME_BENCH/tasks unless absolute")
    ap.add_argument("--arms", default="workspace,loome")
    ap.add_argument("--repeat", type=int, default=1, help="ref builds per task and arm (3 flags flaky graders)")
    ap.add_argument("--out", help="parent of the oracle arm builds (default: a fresh oracle-* dir under "
                                  "$BENCH_ARMS_ROOT, not a temp dir: the rm guards exempt temp paths, so the "
                                  "portability restore checks cannot pass there)")
    ap.add_argument("--keep", action="store_true", help="keep the builds (default: moved to the Trash per task)")
    ap.add_argument("--report", help="write the results as JSON")
    ap.add_argument("--workspace-src", default=None, help="default $WORKSPACE_SRC; one of the two is required")
    ap.add_argument("--loome-src", default=str(BENCH.parent.parent))
    ap.add_argument("--code-root", default=None)
    ap.add_argument("--no-post-setup", action="store_true", help="skip post-setup (reproduces the old build order)")
    a = ap.parse_args(argv)
    try:
        a.workspace_src = require_workspace(a.workspace_src)
    except BuildError as e:
        print(str(e), file=sys.stderr)
        return e.code
    tasks = task_dirs(a.tasks)
    if not tasks:
        print(f"no task folders match {a.tasks}", file=sys.stderr)
        return 2
    if a.out:
        out_root = Path(a.out)
    else:
        arms_root = Path(os.environ.get("BENCH_ARMS_ROOT") or DEFAULT_ARMS_ROOT)
        arms_root.mkdir(parents=True, exist_ok=True)
        out_root = Path(tempfile.mkdtemp(prefix="oracle-", dir=arms_root))
    out_root.mkdir(parents=True, exist_ok=True)
    if is_temp(out_root):
        print(f"warning: {out_root} is under a temp dir; the rm guards exempt temp paths, so deletion-guard "
              "checks (portability restore_check) fail there", file=sys.stderr)
    oracle = Oracle(a.workspace_src, a.loome_src, a.code_root, post_setup=not a.no_post_setup)
    cleanup = not a.keep
    results = run_all(oracle, tasks, [x for x in a.arms.split(",") if x], out_root, a.repeat, cleanup,
                      log=lambda m: print(m, flush=True))
    failed = [(r["task"], r["arm"], c["check"], c["detail"]) for r in results for c in r["checks"] if c["status"] == FAIL]
    warned = [(r["task"], r["arm"], c["check"], c["detail"]) for r in results for c in r["checks"] if c["status"] == WARN]
    print(f"\n{len(results)} task-arm pairs, {len(failed)} failing check(s), {len(warned)} warning(s)")
    for f in failed:
        print(f"  FAIL {f[0]} {f[1]} {f[2]}: {f[3]}")
    for f in warned:
        print(f"  WARN {f[0]} {f[1]} {f[2]}: {f[3][:300]}")
    if a.report:
        Path(a.report).write_text(json.dumps({"results": results, "pass": not failed}, indent=2, ensure_ascii=False) + "\n")
    if cleanup and not any(out_root.iterdir()):
        discard(out_root)
    else:
        print(f"arms kept under {out_root}")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
