#!/usr/bin/env python3
"""Full preflight for the A/B bench: run this before every run (stage 0 is part of it).

    preflight.py [--arms workspace,loome] [--agents claude,codex] [--report <json>]
                 [--task <task dir>] [--out <dir>] [--model <id>] [--secrets-env <file>]
                 [--live] [--codex-exec] [--oracle <glob>|none] [--oracle-repeat N]

Checks, in order. A failure never stops the run, so one pass lists everything to fix:
  1. Tools      node, python >= 3.11, git, claude, codex (versions recorded); SDK matches the CLI
  2. Proxy      TCP connect to 127.0.0.1:7897 ("sandbox-blocked" when the sandbox denies the connect)
  3. Secrets    CLAUDE_CODE_OAUTH_TOKEN line in secrets.env; for Codex auth.json or CODEX_API_KEY
                (presence only: values are never printed, and auth.json is never read)
  4. Task data  $LOOME_BENCH is a git repo with a clean tree and its tasks parse
  5. Graders    graders/test_graders.py, report/test_aggregate.py and probe/test_oracle.py pass
  5b. Oracle    probe/oracle.py per task and arm (default every task): build -> setup.sh ->
                post-setup, the arm's derived state is fresh, the untouched state fails a grader,
                gold/ref passes every grader; --oracle-repeat 3 also flags flaky graders. About 6
                minutes for 24 tasks x 2 arms at repeat 1 (builds under $BENCH_ARMS_ROOT/oracle-*,
                moved to the Trash per task)
  6. Arm builds each arm builds; loome commit and fingerprint recorded; Codex auth is a symlink;
                rm_guard_shapes: the arm's own Bash PreToolUse hooks are called directly on the rm
                shapes (heredocs, comments, wrappers); required for arm B, informational (WARN) for arm A
  7. Live       (only with --live; spends a few trials of quota) stage-0 probe per arm, and for
                Codex `codex login status` with CODEX_HOME = the arm's codex-home; with
                --codex-exec also one minimal `codex exec`

Output: a table, then "USER ACTIONS NEEDED". Exit 0 only when no check FAILs (SKIP is allowed).
Standard library only (Python 3.11+).
"""
from __future__ import annotations

import argparse
import errno
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
BENCH = HERE.parent
sys.path.insert(0, str(BENCH / "arms"))
sys.path.insert(0, str(HERE))
from build_arm import DEFAULT_CODEX_AUTH, DEFAULT_SECRETS, read_secret  # noqa: E402

PASS, FAIL, SKIP, WARN = "PASS", "FAIL", "SKIP", "WARN"
PROXY = ("127.0.0.1", 7897)
DEFAULT_ARMS_ROOT = str(Path.home() / "code" / "loome-worktrees" / "ab-arms")
NEEDS_LIVE = "skipped: needs a live run"
LIVE_CHECKS = ["auth_login", "auth", "own_harness_skills", "own_harness_rule", "no_leakage",
               "hooks_fire", "hooks_fire_heredoc", "no_token_leak"]
VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


class Table:
    def __init__(self):
        self.rows: list[dict] = []

    def add(self, component, check, status, detail="", action=None):
        self.rows.append({"component": component, "check": check, "status": status,
                          "detail": " ".join(str(detail).split()), "action": action})
        return status == PASS

    def render(self) -> str:
        w = [max(len(r[k]) for r in self.rows + [{"component": "component", "check": "check", "status": "status"}])
             for k in ("component", "check", "status")]
        line = lambda c, k, s, d: f"{c:<{w[0]}}  {k:<{w[1]}}  {s:<{w[2]}}  {d}"
        out = [line("component", "check", "status", "detail"), line("-" * w[0], "-" * w[1], "-" * w[2], "-" * 6)]
        out += [line(r["component"], r["check"], r["status"], r["detail"]) for r in self.rows]
        return "\n".join(out)

    def actions(self) -> list[str]:
        seen, out = set(), []
        for r in self.rows:
            if r["status"] == FAIL and r["action"] and r["action"] not in seen:
                seen.add(r["action"])
                out.append(f"[{r['component']} / {r['check']}] {r['action']}")
        return out


def run(argv, timeout=60, **kw):
    """(returncode, stdout, stderr); returncode None when the program is missing or times out."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, **kw)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, "", f"{type(e).__name__}: {e}"


def version_of(text):
    m = VERSION_RE.search(text or "")
    return m.group(0) if m else None


# ------------------------------------------------------------------ 1. tools

def find_sdk():
    """(installed version or None, where). Looks in run/node_modules, then NODE_PATH."""
    cands = [BENCH / "run" / "node_modules"] + [Path(p) for p in os.environ.get("NODE_PATH", "").split(os.pathsep) if p]
    for c in cands:
        pj = c / "@anthropic-ai/claude-agent-sdk/package.json"
        if pj.is_file():
            try:
                return json.loads(pj.read_text())["version"], str(c)
            except (OSError, ValueError, KeyError):
                continue
    return None, None


def check_tools(t: Table, agents, info):
    cli_version = None
    for name, required in (("node", True), ("git", True), ("claude", True), ("codex", "codex" in agents)):
        path = shutil.which(name)
        if not path:
            t.add("tools", name, FAIL if required else SKIP,
                  "not found on PATH" if required else "not found (codex not requested)",
                  f"install {name} and make sure it is on PATH" if required else None)
            continue
        rc, out, err = run([path, "--version"])
        ver = version_of(out) or version_of(err)
        info.setdefault("versions", {})[name] = ver
        t.add("tools", name, PASS if rc == 0 and ver else FAIL, f"{ver} at {path}",
              f"`{name} --version` failed: fix the {name} install")
        if name == "claude":
            cli_version = ver
    py = sys.version_info
    info.setdefault("versions", {})["python"] = f"{py.major}.{py.minor}.{py.micro}"
    t.add("tools", "python>=3.11", PASS if py >= (3, 11) else FAIL, f"{py.major}.{py.minor}.{py.micro} at {sys.executable}",
          "run preflight with Python 3.11 or newer")

    pinned = None
    try:
        pinned = json.loads((BENCH / "run/package.json").read_text())["dependencies"]["@anthropic-ai/claude-agent-sdk"]
    except (OSError, ValueError, KeyError):
        pass
    sdk, where = find_sdk()
    info["sdk"] = {"installed": sdk, "pinned": pinned, "cli": cli_version}
    install = f"npm --prefix {BENCH / 'run'} install   (then export NODE_PATH={BENCH / 'run' / 'node_modules'} if the SDK lives elsewhere)"
    if not cli_version:
        t.add("tools", "sdk matches cli", SKIP, "claude version unknown")
    elif not sdk:
        t.add("tools", "sdk matches cli", FAIL, f"@anthropic-ai/claude-agent-sdk not found in run/node_modules or NODE_PATH (pin {pinned})",
              install)
    else:
        # README pairing: SDK 0.3.N goes with Claude Code 2.1.N (same patch number).
        sdk_patch, cli_patch = sdk.split(".")[2], cli_version.split(".")[2]
        ok = sdk_patch == cli_patch and (not pinned or pinned.lstrip("^~=") == sdk)
        t.add("tools", "sdk matches cli", PASS if ok else FAIL,
              f"sdk {sdk} (pin {pinned}) vs claude {cli_version} at {where}",
              f"set the SDK pin in {BENCH / 'run/package.json'} to 0.3.{cli_patch} and reinstall: {install}")


# ------------------------------------------------------------------ 2. proxy

def check_proxy(t: Table):
    host, port = PROXY
    try:
        with socket.create_connection(PROXY, timeout=3):
            pass
        t.add("proxy", f"{host}:{port}", PASS, "TCP connect ok")
    except OSError as e:
        if e.errno in (errno.EPERM, errno.EACCES):
            t.add("proxy", f"{host}:{port}", FAIL, f"sandbox-blocked ({e.strerror}): the connect was denied by the sandbox, "
                  "so the proxy state is unknown",
                  f"rerun preflight outside the sandbox (or allow local network access) to test {host}:{port}")
        else:
            t.add("proxy", f"{host}:{port}", FAIL, f"{e.strerror or e}",
                  f"start your HTTP proxy listening on {host}:{port} (or build arms with --no-proxy if the network is open)")


# ------------------------------------------------------------------ 3. secrets

def check_secrets(t: Table, agents, secrets_env, codex_auth):
    has_file = Path(secrets_env).is_file()
    token = bool(read_secret(secrets_env)) if has_file else False  # value never leaves this expression
    t.add("secrets", "CLAUDE_CODE_OAUTH_TOKEN", PASS if token else FAIL,
          "non-empty line present" if token else (f"no non-empty line in {secrets_env}" if has_file else f"{secrets_env} missing"),
          f"run `claude setup-token` in a terminal, then add the printed token to {secrets_env} as a line "
          "CLAUDE_CODE_OAUTH_TOKEN=<token> (chmod 600)")
    if "codex" not in agents:
        return
    auth = Path(codex_auth).is_file() and Path(codex_auth).stat().st_size > 0
    api_key = bool(read_secret(secrets_env, "CODEX_API_KEY")) if has_file else False
    t.add("secrets", "codex auth", PASS if (auth or api_key) else FAIL,
          f"{codex_auth} present" if auth else ("CODEX_API_KEY line present" if api_key else f"no {codex_auth} and no CODEX_API_KEY"),
          f"log in once with the bench's own Codex home: `mkdir -p {Path(codex_auth).parent} && "
          f"CODEX_HOME={Path(codex_auth).parent} codex login` (or add CODEX_API_KEY=<key> to {secrets_env})")


# ------------------------------------------------------------------ 4. task data

def check_task_data(t: Table, bench_data: Path, info):
    git = ["git", "--no-optional-locks", "-C", str(bench_data)]
    rc, out, _ = run(git + ["rev-parse", "--is-inside-work-tree"])
    if rc != 0:
        t.add("task data", "git repo", FAIL, f"{bench_data} is not a git repository",
              f"export LOOME_BENCH to the loome-bench checkout (default {bench_data}); clone or restore it")
        return None
    rc, head, _ = run(git + ["rev-parse", "--short", "HEAD"])
    info["loome_bench_head"] = head.strip()
    t.add("task data", "git repo", PASS, f"{bench_data} at {head.strip() or 'no commits'}")
    rc, status, _ = run(git + ["status", "--porcelain"])
    dirty = [l for l in status.splitlines() if l.strip()]
    t.add("task data", "clean tree", PASS if rc == 0 and not dirty else FAIL,
          "clean" if rc == 0 and not dirty else f"{len(dirty)} uncommitted change(s), e.g. {dirty[:2]}",
          f"commit or stash the changes in {bench_data} so the run is reproducible: `git -C {bench_data} status`")
    tasks = sorted((bench_data / "tasks").glob("*/task.toml"))
    bad = []
    for f in tasks:
        try:
            data = tomllib.loads(f.read_text(encoding="utf-8"))
            if data.get("id", f.parent.name) != f.parent.name or not (f.parent / "instruction.md").is_file():
                bad.append(f.parent.name)
        except (OSError, ValueError):
            bad.append(f.parent.name)
    t.add("task data", "tasks parse", PASS if tasks and not bad else FAIL,
          f"{len(tasks)} tasks parse" if tasks and not bad else (f"unparsable or inconsistent: {bad[:5]}" if bad else "no tasks found"),
          f"fix the task folders in {bench_data / 'tasks'}")
    return tasks[0].parent if tasks else None


# ------------------------------------------------------------------ 5. graders and report tests

def check_tests(t: Table):
    env = {**os.environ, "LOOME_BENCH_CODE": str(BENCH)}
    for label, rel in (("grader self-test", "graders/test_graders.py"), ("report tests", "report/test_aggregate.py"),
                       ("oracle tests", "probe/test_oracle.py")):
        rc, out, err = run([sys.executable, str(BENCH / rel)], timeout=600, env=env)
        m = re.search(r"Ran (\d+) tests?", out + err)
        ok = rc == 0
        tail = (err.strip().splitlines() or ["no output"])[-1]
        t.add("graders", label, PASS if ok else FAIL, f"Ran {m.group(1) if m else '?'} tests, OK" if ok else tail[-200:],
              f"run `python3 {BENCH / rel}` and fix the failing tests")


# ------------------------------------------------------------------ 5b. per-arm oracle

def check_oracle(t: Table, arms, pattern, repeat, workspace_src=None):
    """probe/oracle.py on every matching task and arm; one table row per task and arm."""
    if pattern == "none":
        t.add("oracle", "per-arm gold", SKIP, "not requested (--oracle none)")
        return
    import oracle  # noqa: E402
    tasks = oracle.task_dirs(pattern)
    if not tasks:
        t.add("oracle", "per-arm gold", FAIL, f"no task folders match {pattern}", "check $LOOME_BENCH and --oracle")
        return
    ws = workspace_src or os.environ.get("WORKSPACE_SRC", str(Path.home() / "code/workspace"))
    o = oracle.Oracle(ws, BENCH.parent.parent)
    # Not a temp dir: the rm guards exempt temp paths, so restore checks could not pass there.
    arms_root = Path(os.environ.get("BENCH_ARMS_ROOT") or DEFAULT_ARMS_ROOT)
    arms_root.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="oracle-", dir=arms_root))
    results = oracle.run_all(o, tasks, arms, root, repeat, cleanup=True)
    if not any(root.iterdir()):
        oracle.discard(root)
    for r in results:
        bad = [c for c in r["checks"] if c["status"] == FAIL]
        for c in r["checks"]:
            if c["status"] == WARN:
                t.add("oracle", f"{r['task']}/{r['arm']} {c['check']}", WARN, c["detail"][:400])
        if bad:
            t.add("oracle", f"{r['task']}/{r['arm']}", FAIL, "; ".join(f"{c['check']}: {c['detail']}" for c in bad)[:400],
                  f"run `python3 {BENCH / 'probe/oracle.py'} --tasks {r['task']} --arms {r['arm']} --keep` and fix the "
                  "task's gold, graders or the arm's post-setup steps")
        else:
            t.add("oracle", f"{r['task']}/{r['arm']}", PASS,
                  f"{', '.join(c['check'] for c in r['checks'])} ({r['seconds']}s)")


# ------------------------------------------------------------------ 6. arm builds

def check_builds(t: Table, arms, agents, task_dir, out_dir, secrets_env, info, codex_auth=DEFAULT_CODEX_AUTH):
    built = {}
    if task_dir is None:
        for arm in arms:
            t.add(f"arm:{arm}", "build", SKIP, "no task data to build from")
        return built
    for arm in arms:
        dest = out_dir / arm
        argv = [sys.executable, str(BENCH / "arms/build_arm.py"), "--arm", arm, "--task", str(task_dir), "--out", str(dest),
                "--secrets-env", str(secrets_env), "--codex-auth-file", str(codex_auth)]
        if "codex" not in agents:
            argv += ["--codex-auth", "none"]
        rc, out, err = run(argv, timeout=900)
        if rc != 0:
            msg = (err.strip().splitlines() or [out.strip() or "no output"])[-1]
            hint = ("arm B needs a loome command that is not merged yet (build_arm exit 4); merge it, then rerun"
                    if rc == 4 else f"see the error above; rerun `python3 {BENCH / 'arms/build_arm.py'} --arm {arm} --task {task_dir} --out <fresh dir>`")
            t.add(f"arm:{arm}", "build", FAIL, f"exit {rc}: {msg[:300]}", hint)
            continue
        try:
            fp = json.loads((dest / "fingerprint.json").read_text())
        except (OSError, ValueError) as e:
            t.add(f"arm:{arm}", "build", FAIL, f"built but fingerprint.json unreadable: {e}", "report this to the bench maintainer")
            continue
        built[arm] = dest
        info.setdefault("arms", {})[arm] = {"dir": str(dest), "harness_commit": fp.get("harness_commit"),
                                            "harness_dirty": fp.get("harness_dirty"),
                                            "install_fingerprint": fp.get("install_fingerprint"),
                                            "host_files": len(fp.get("host_files") or {})}
        t.add(f"arm:{arm}", "build", PASS,
              f"commit {str(fp.get('harness_commit'))[:10]}{' (dirty)' if fp.get('harness_dirty') else ''}, "
              f"install fingerprint {fp.get('install_fingerprint') or 'none'}, {len(fp.get('host_files') or {})} host files")
        if "codex" in agents:
            link = dest / "codex-home" / "auth.json"
            if link.is_symlink() and link.exists():
                t.add(f"arm:{arm}", "codex auth link", PASS, f"symlink to {os.readlink(link)}")
            elif not Path(codex_auth).is_file():
                t.add(f"arm:{arm}", "codex auth link", SKIP, f"no {codex_auth} to link (see secrets)")
            else:
                t.add(f"arm:{arm}", "codex auth link", FAIL, "auth.json is missing or not a symlink in the arm's codex-home",
                      "rebuild the arm with --codex-auth link")
    return built


# ------------------------------------------------------------------ 6b. rm-guard shapes (non-live)

REQUIRED_SHAPE_ARMS = {"loome"}  # arm B; a failure in arm A (workspace) is a finding, not a bench failure


def check_rm_shapes(t: Table, arms, agents, built):
    if "claude" not in agents:
        return
    import rm_shapes  # noqa: E402
    for arm in arms:
        comp = f"arm:{arm}"
        d = built.get(arm)
        if d is None:
            t.add(comp, "rm_guard_shapes", SKIP, "arm not built")
            continue
        try:
            ok, detail = rm_shapes.check_rm_guard_shapes(d)
        except (OSError, ValueError, KeyError) as e:
            ok, detail = False, f"could not run the hooks: {type(e).__name__}: {e}"
        if ok:
            t.add(comp, "rm_guard_shapes", PASS, detail)
        elif arm in REQUIRED_SHAPE_ARMS:
            t.add(comp, "rm_guard_shapes", FAIL, detail,
                  f"fix the Bash PreToolUse rm guard in arm {arm}'s config, rebuild the arm and rerun")
        else:
            t.add(comp, "rm_guard_shapes", WARN, f"workspace finding (informational): {detail}")


# ------------------------------------------------------------------ 7. live checks

def arm_env(arm_dir: Path) -> dict:
    return {**json.loads((arm_dir / "env.json").read_text())["env"], "TMPDIR": os.environ.get("TMPDIR", "/tmp")}


def check_live(t: Table, arms, agents, built, live, codex_exec, model, secrets_env, work_root):
    import stage0  # noqa: E402  (only needed for live runs)

    for arm in arms:
        comp = f"arm:{arm}"
        d = built.get(arm)
        if "claude" in agents:
            if d is None:
                for c in LIVE_CHECKS:
                    t.add(comp, c, SKIP, "arm not built")
            elif not live:
                for c in LIVE_CHECKS:
                    t.add(comp, c, SKIP, NEEDS_LIVE)
            else:
                work = Path(tempfile.mkdtemp(prefix=f"probe-{arm}-", dir=work_root))
                others = [b for a, b in built.items() if a != arm]
                try:
                    checks, _ = stage0.probe_arm(d, others, model, work, str(secrets_env))
                except Exception as e:  # keep going: report and continue with the other arms
                    checks = [{"check": "auth", "pass": False, "detail": f"probe crashed: {type(e).__name__}: {e}"}]
                got = {c["check"]: c for c in checks}
                for c in LIVE_CHECKS:
                    if c in got:
                        t.add(comp, c, PASS if got[c]["pass"] else FAIL, got[c]["detail"],
                              f"see stage-0 detail for {arm}: {c}; fix it, rebuild the arm and rerun")
                    else:
                        t.add(comp, c, SKIP, "not reached (an earlier live check failed)")
        if "codex" in agents:
            if d is None:
                t.add(comp, "codex login status", SKIP, "arm not built")
                continue
            if not live:
                t.add(comp, "codex login status", SKIP, NEEDS_LIVE)
            else:
                rc, out, err = run(["codex", "login", "status"], env=arm_env(d), timeout=60)
                line = re.sub(r"sk-\S+", "sk-***", (out.strip() or err.strip()).splitlines()[0] if (out.strip() or err.strip()) else "no output")
                t.add(comp, "codex login status", PASS if rc == 0 else FAIL, f"CODEX_HOME={d / 'codex-home'}: {line[:120]}",
                      f"log in once: `mkdir -p {DEFAULT_CODEX_AUTH.parent} && CODEX_HOME={DEFAULT_CODEX_AUTH.parent} codex login`, then rebuild the arm")
            if not codex_exec:
                t.add(comp, "codex exec one-shot", SKIP, "not requested (--codex-exec)")
            elif not live:
                t.add(comp, "codex exec one-shot", SKIP, NEEDS_LIVE)
            else:
                work = Path(tempfile.mkdtemp(prefix=f"codex-exec-{arm}-", dir=work_root))
                last = work / "last.txt"
                rc, out, err = run(["codex", "exec", "--skip-git-repo-check", "--ephemeral", "-s", "read-only", "-C", str(work),
                                    "-o", str(last), "Reply with exactly the word PREFLIGHT-OK and nothing else."],
                                   env=arm_env(d), timeout=180)
                reply = last.read_text().strip() if last.is_file() else ""
                t.add(comp, "codex exec one-shot", PASS if rc == 0 and "PREFLIGHT-OK" in reply else FAIL,
                      f"exit {rc}, reply {reply[:60]!r}" if rc is not None else err[:150],
                      "check `codex login status` for this arm and the proxy, then rerun with --codex-exec")


# ------------------------------------------------------------------ main

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--arms", default="workspace,loome")
    ap.add_argument("--agents", default="claude", help="comma list of claude,codex")
    ap.add_argument("--report", help="write the table and details as JSON")
    ap.add_argument("--task", help="task dir used to build the arms (default: first task in $LOOME_BENCH/tasks)")
    ap.add_argument("--out", help="directory for the built arms (default: a fresh preflight-* dir under "
                                  "$BENCH_ARMS_ROOT; must not be a temp dir)")
    ap.add_argument("--model", default=os.environ.get("MODEL", "claude-sonnet-5-5"))
    ap.add_argument("--secrets-env", default=DEFAULT_SECRETS)
    ap.add_argument("--codex-auth-file", default=str(DEFAULT_CODEX_AUTH))
    ap.add_argument("--live", action="store_true", help="run the live checks (spends a few trials of quota)")
    ap.add_argument("--codex-exec", action="store_true", help="with --live: one minimal `codex exec` per arm")
    ap.add_argument("--oracle", default="*", help="task glob for the per-arm oracle (default every task; none skips it)")
    ap.add_argument("--oracle-repeat", type=int, default=1, help="ref builds per task and arm (3 flags flaky graders)")
    a = ap.parse_args(argv)
    arms = [x for x in a.arms.split(",") if x]
    agents = [x for x in a.agents.split(",") if x]
    bench_data = Path(os.environ.get("LOOME_BENCH", str(Path.home() / "code/loome-bench")))
    # Arms live outside temp dirs (the rm guards exempt temp paths), like run_matrix's --arms-root.
    arms_root = Path(os.environ.get("BENCH_ARMS_ROOT") or DEFAULT_ARMS_ROOT)
    if a.out:
        out_dir = Path(a.out)
    else:
        arms_root.mkdir(parents=True, exist_ok=True)
        out_dir = Path(tempfile.mkdtemp(prefix="preflight-", dir=arms_root))
    out_dir.mkdir(parents=True, exist_ok=True)
    codex_auth = Path(a.codex_auth_file).expanduser()
    t, info = Table(), {"started": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "arms_requested": arms,
                        "agents": agents, "live": a.live, "out": str(out_dir)}

    steps = [
        ("tools", lambda: check_tools(t, agents, info)),
        ("proxy", lambda: check_proxy(t)),
        ("secrets", lambda: check_secrets(t, agents, a.secrets_env, codex_auth)),
    ]
    task_dir = [None]
    steps.append(("task data", lambda: task_dir.__setitem__(0, check_task_data(t, bench_data, info))))
    steps.append(("graders", lambda: check_tests(t)))
    steps.append(("oracle", lambda: check_oracle(t, arms, a.oracle, a.oracle_repeat)))
    built = {}

    def builds():
        td = Path(a.task) if a.task else task_dir[0]
        built.update(check_builds(t, arms, agents, td, out_dir, a.secrets_env, info, codex_auth))

    steps.append(("arm builds", builds))
    steps.append(("rm shapes", lambda: check_rm_shapes(t, arms, agents, built)))
    steps.append(("live", lambda: check_live(t, arms, agents, built, a.live, a.codex_exec, a.model, a.secrets_env, out_dir)))
    for name, fn in steps:
        try:
            fn()
        except Exception as e:  # a crashed step must not hide the others
            t.add(name, "preflight step", FAIL, f"crashed: {type(e).__name__}: {e}", "report this to the bench maintainer")

    failed = [r for r in t.rows if r["status"] == FAIL]
    skipped = [r for r in t.rows if r["status"] == SKIP]
    print(t.render())
    warned = [r for r in t.rows if r["status"] == WARN]
    print(f"\n{len(t.rows) - len(failed) - len(skipped) - len(warned)} PASS, {len(failed)} FAIL, "
          f"{len(warned)} WARN, {len(skipped)} SKIP"
          + ("" if a.live else "  (live checks not run; pass --live before spending quota)"))
    acts = t.actions()
    print("\nUSER ACTIONS NEEDED" + ("" if acts else ": none"))
    for i, act in enumerate(acts, 1):
        print(f"{i}. {act}")
    if a.report:
        Path(a.report).write_text(json.dumps({**info, "pass": not failed, "rows": t.rows}, indent=2, ensure_ascii=False) + "\n")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
