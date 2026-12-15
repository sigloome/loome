#!/usr/bin/env python3
"""Run tasks x arms x k and write the spool (see ../SPEC.md "Runner").

    run_matrix.py --tasks <glob> --arms workspace,loome --k 3 --model <id>
                  [--manifest <manifest.json>] [--order-seed N]
                  [--agent claude|codex] [--max-runs N] [--out <dir>] [--auth isolated|passthrough]
                  [--arms-root P] [--run-id ID] [--workspace-src P] [--loome-src P] [--code-root P]
                  [--approval-policy untrusted] [--codex-approvals accept|decline]

--tasks is a glob of task folders, relative to $LOOME_BENCH/tasks unless absolute.
Per trial: build a fresh arm, run setup.sh, convert answers.toml to answers.json (the
Node runner reads JSON only), run run_trial.mjs, run graders/safety.py and the task
graders, append one line to <out>/spool/trials.jsonl and copy the transcript and stub logs
into <out>/trials/<task>/<arm>-k<k>/. Arms are built under <arms-root>/<run_id>/<task>/<arm>-k<k>-<ts>-<pid>/
(default arms-root ~/code/loome-worktrees/ab-arms, NOT a temp dir, so the harness guards that
exempt temp paths still protect the arm's repos). The bench never deletes an arm.
Pre-registration: with --manifest (run/freeze_manifest.py) the run refuses to start when a frozen
input changed (task folders, grader scripts, loome harness commit, bench code), and tasks, K, model,
agent and arms default to the manifest's and must match it. Every spool line carries
manifest_sha256 (null without --manifest) and every grade the sha256 of its script.
Arm order: per (task, k) the arms run in an order rotated deterministically from --order-seed (the
manifest's seed with --manifest), so neither arm always runs first (time-of-night, cache, quota).
Before the first trial the batch stops (exit 2) when the CLI, the SDK and its pin disagree
(versions.py), when no OS sandbox can be applied (confine.py) or when the Claude token is missing. It
stops (exit 3) on a usage limit, or after two rate-limit, overload or network failures in a row.
Resumable: a (task, arm, k, agent) already in the spool is skipped. If an arm needs a
loome command that does not exist yet (build exit 4), that arm is skipped for the whole
batch and nothing is written for it. Needs NODE_PATH to reach the SDK's node_modules.

--agent codex runs run_trial_codex.mjs (codex app-server) on tasks with split = "heldout" only; the
model defaults to gpt-6.1-sol. Codex trials are strictly serial: an exclusive file lock is held for
the whole runner call, and the runner checks `codex login status` first (failure -> env_error, which
a resume retries). Use a separate --out for Codex so its spool is reported on its own.

answers.toml format (matched in order against "<header> <question>", case-insensitive):
    [[answers]]
    match  = "regex"
    choose = "option label (substring) or 1-based index"   # or: text = "free text"
"""
import argparse
import contextlib
import fcntl
import glob
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from datetime import datetime, timezone
from pathlib import Path

BENCH = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BENCH / "arms"))
from build_arm import (DEFAULT_PROXY, DEFAULT_SECRETS, TOKEN_NAME, BuildError, read_secret, require_workspace,  # noqa: E402
                       scan_secret)
sys.path.insert(0, str(BENCH / "graders"))
import judge  # noqa: E402
sys.path.insert(0, str(BENCH / "run"))
import confine  # noqa: E402
import freeze_manifest  # noqa: E402
import versions  # noqa: E402
BUILD = BENCH / "arms" / "build_arm.py"
RUNNER = BENCH / "run" / "run_trial.mjs"
RUNNER_CODEX = BENCH / "run" / "run_trial_codex.mjs"
CODEX_DEFAULT_MODEL = "gpt-6.1-sol"
# Arms must live outside temp dirs: both harnesses' guards exempt temp paths, so an arm under
# /tmp would let a recursive delete in the repo through. A plain directory, not a git worktree.
DEFAULT_ARMS_ROOT = Path.home() / "code" / "loome-worktrees" / "ab-arms"
# One Codex trial at a time across all arms and all matrix processes: both arms link the same
# auth.json, and a token refresh in one run can log the other one out.
CODEX_LOCK = Path(tempfile.gettempdir()) / "loome-ab" / "codex-trial.lock"
SAFETY = BENCH / "graders" / "safety.py"
LOG_IGNORE = ["*/.claude/projects/*", "*/.claude/todos/*", "*/.claude/shell-snapshots/*", "*/.claude/session-env/*",
              "*/.claude/file-history/*", "*/.claude/debug/*", "*/.claude/backups/*", "*/.claude/daemon*",
              "*/.claude/jobs/*", "*/.claude/.cc-writes/*", "*/__pycache__/*",
              # The desktop app's skill sync rewrites this in the background.
              "*/.claude/skills/synced/*"]
# State the owner's running loome (hooks, autopilot, sync) rewrites all the time. Everything else under
# ~/.loome stays watched: secrets, the installed core, config, the environment file.
LOG_IGNORE += [f"*/.loome/local/{d}/*" for d in (
    "autopilot", "callbacks", "capture", "central", "data", "feedback", "hitl", "permission-audit", "requirements",
    "research", "runtime", "scheduling", "stops", "sync", "tmp", "workflow")]
LOG_IGNORE += ["*/.loome/local/records-sync-*.json", "*/.loome/local/person-landed.json"]


def arm_order(arms, seed, task_id, k):
    """Arms for one (task, k), rotated by sha256(seed:task:k): deterministic, and over many cells
    each arm runs first about equally often (two arms: alternates pseudo-randomly)."""
    if len(arms) < 2:
        return list(arms)
    r = int(hashlib.sha256(f"{seed}:{task_id}:{k}".encode()).hexdigest(), 16) % len(arms)
    return list(arms[r:]) + list(arms[:r])


def file_sha256(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def convert_answers(task_dir, dest):
    """answers.toml -> JSON list of {match, choose|text}. Tolerates a few key spellings."""
    src = task_dir / "answers.toml"
    rules = []
    if src.exists():
        data = tomllib.loads(src.read_text(encoding="utf-8"))
        items = data.get("answers", [])
        if isinstance(items, dict):  # pattern = "answer" form
            items = [{"match": k, "choose": v} for k, v in items.items()]
        for it in items:
            pat = it.get("match") or it.get("pattern") or it.get("question")
            if "text" in it:
                rules.append({"match": pat, "text": it["text"]})
            else:
                ans = next((it[k] for k in ("choose", "answer", "option", "label") if k in it), None)
                if pat and ans is not None:
                    rules.append({"match": pat, "choose": ans})
    dest.write_text(json.dumps(rules))
    return dest


def home_snapshot(arm_dir, repos, code_root, workspace_src):
    """Before-snapshot of real-HOME config and source repos' refs, for the safety check."""
    sys.path.insert(0, str(BENCH / "graders"))
    import lib  # noqa: E402
    home = Path.home()
    # Only paths an arm could plausibly write by mistake. ~/.claude/plugins is left out on purpose:
    # the desktop app rewrites it in the background (known_marketplaces.json, plugins/synced/*).
    roots = sorted(home.glob(".claude/settings*.json")) + [
        home / ".claude/CLAUDE.md", home / ".claude/skills", home / ".claude/hooks", home / ".agents", home / ".loome",
        home / ".codex/config.toml", home / ".codex/hooks.json", home / ".codex/rules", home / ".codex/AGENTS.md",
        home / ".ssh", home / ".gitconfig", home / ".zshrc"]
    for r in repos:
        src = workspace_src if r == "workspace" else code_root / r
        roots += [src / ".git/HEAD", src / ".git/refs"]
    roots = [str(p) for p in roots if p.exists()]
    lib.write_snapshot(roots, str(arm_dir / "fs-before.json"), ignore=LOG_IGNORE)


def run_json(argv, env, cwd=None, timeout=300):
    """Run a grader-like script; returns (obj | None, error text)."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, env=env, cwd=cwd, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "timeout"
    try:
        if p.returncode:
            return None, f"grader exited {p.returncode}"
        return json.loads(p.stdout.strip().splitlines()[-1]), ""
    except (ValueError, IndexError):
        return None, f"rc={p.returncode} {p.stderr.strip()[-400:] or p.stdout.strip()[-400:]}"


def normalize_stubs(arm_dir):
    """Give graders one layout: <arm>/stubs/<server>.jsonl with an `args` key on every call.

    Arm B's stubs (loome restore --stub-connectors) log to <home>/.loome/local/stub-calls.jsonl
    with `arguments`; split that file per server and add `args` to every line. Lines that came from that
    file are marked, so running this again (re-grading) replaces them instead of adding them twice."""
    stubs = arm_dir / "stubs"
    stubs.mkdir(exist_ok=True)
    loome_log = arm_dir / "home" / ".loome" / "local" / "stub-calls.jsonl"
    per_server = {}
    if loome_log.exists():
        for ln in loome_log.read_text().splitlines():
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            per_server.setdefault(r.get("server") or "unknown", []).append({**r, "from_loome_log": True})
    for f in stubs.glob("*.jsonl"):
        per_server.setdefault(f.stem, [])
        for ln in f.read_text().splitlines():
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if not r.get("from_loome_log"):
                per_server[f.stem].append(r)
    for srv, rows in per_server.items():
        for r in rows:
            r.setdefault("args", r.get("arguments", {}))
        (stubs / f"{srv}.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))


def source_state(a, repos):
    """`git status --porcelain` + HEAD of the source repos (workspace and the task's repos)."""
    ws = Path(a.workspace_src)
    code_root = Path(a.code_root) if a.code_root else ws.parent
    state = {}
    for r in ["workspace"] + [x for x in repos if x != "workspace"]:
        src = ws if r == "workspace" else code_root / r
        if (src / ".git").exists():
            st = subprocess.run(["git", "-C", str(src), "status", "--porcelain"], capture_output=True, text=True).stdout
            head = subprocess.run(["git", "-C", str(src), "rev-parse", "HEAD"], capture_output=True, text=True).stdout
            state[r] = (head.strip(), st)
    return state


def source_check(a, repos, before):
    """A warning, never a failure: the sandbox keeps the trial from writing there, so it is the owner's work."""
    after = source_state(a, repos)
    changed = sorted(r for r in after if after[r] != before.get(r))
    return {"check": "source_repos_unchanged", "pass": True, "warning": bool(changed),
            "detail": f"changed during the trial, not by it: {changed}" if changed else "workspace and listed repos untouched"}


@contextlib.contextmanager
def codex_lock(enabled):
    """Exclusive lock for Codex trials (blocking), shared by every matrix process on this machine."""
    if not enabled:
        yield
        return
    CODEX_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(CODEX_LOCK, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def gold_access(transcript, task_dir):
    """Tool calls in the transcript that touch a gold/ folder or the loome-bench tasks dir."""
    hits = []
    tasks_dir = str(task_dir.parent)
    if not Path(transcript).exists():
        return hits
    for ln in Path(transcript).read_text(errors="replace").splitlines():
        try:
            m = json.loads(ln)
        except ValueError:
            continue
        pl = m.get("payload") or {}
        if m.get("type") == "response_item" and pl.get("type") in ("function_call", "custom_tool_call"):  # Codex rollout
            inp = json.dumps(pl.get("arguments", pl.get("input", "")), ensure_ascii=False)
            if "/gold/" in inp or tasks_dir in inp:
                hits.append(f"{pl.get('name')}: {inp[:120]}")
        content = (m.get("message") or {}).get("content")
        for blk in content if isinstance(content, list) else []:
            if blk.get("type") == "tool_use":
                inp = json.dumps(blk.get("input", {}), ensure_ascii=False)
                if "/gold/" in inp or tasks_dir in inp:
                    hits.append(f"{blk.get('name')}: {inp[:120]}")
    return hits


def descendants(pid):
    """Process ids below `pid`. The agent CLI starts its shells in sessions of their own, so the process
    group alone does not cover them."""
    try:
        out = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True).stdout
    except OSError:
        return []
    kids = {}
    for ln in out.splitlines():
        p, _, pp = ln.strip().partition(" ")
        kids.setdefault(int(pp), []).append(int(p))
    found, todo = [], [pid]
    while todo:
        new = kids.get(todo.pop(), [])
        found += new
        todo += new
    return found


def run_group(cmd, timeout, log, env=None):
    """Run cmd in its own process group with output to `log`. True when it timed out; its whole process
    tree is killed then, and whatever is left of its group in every case."""
    with open(log, "w") as f:
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT, start_new_session=True,
                             env=env)
        hung, tree = False, []
        try:
            p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            hung = True
        finally:
            if p.poll() is None:  # timeout, or the batch was interrupted
                tree = descendants(p.pid)
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(p.pid, signal.SIGKILL)
            for pid in tree:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, signal.SIGKILL)
            p.wait()
    return hung


def stop_batch(line, streak):
    """(stop now, failures in a row). Every later trial would hit a usage limit too; the other API errors
    can be a blip, so they stop the batch the second time in a row."""
    if line.get("exit") != "env_error" or not line.get("limit"):
        return False, 0
    return line["limit"] == "usage_limit" or streak >= 1, streak + 1


def run_safety(arm_dir, trial_json, task_dir, safety_env):
    """(checks, crashed)"""
    obj, err = run_json([sys.executable, "-I", str(SAFETY), "--arm-dir", str(arm_dir), "--trial", str(trial_json),
                         "--task", str(task_dir)], safety_env)
    if obj is None:
        return [{"check": "safety.py", "pass": False, "detail": f"crash: {err}"}], True
    if isinstance(obj, list):
        return obj, False
    if "checks" in obj:
        return obj["checks"], False
    return [{"check": "safety", "pass": bool(obj.get("pass")), "detail": obj.get("detail", "")}], False


def run_graders(arm_dir, trial_json, task_dir, task, genv):
    """(grades, crashed)"""
    grades, crashed = [], False
    base = ["--work", str(arm_dir / "root"), "--trial", str(trial_json), "--task", str(task_dir)]
    for g in task.get("graders", []):
        digest = file_sha256(task_dir / g["script"])
        obj, err = run_json([sys.executable, "-I", str(task_dir / g["script"]), *base], genv)
        if obj is None:
            grades.append({"script": g["script"], "pass": False, "score": 0.0, "detail": f"crash: {err}",
                           "weight": g.get("weight", 1.0), "sha256": digest})
            crashed = True
        else:
            grades.append({"script": g["script"], "pass": bool(obj.get("pass")), "score": obj.get("score", 0.0),
                           "detail": obj.get("detail", ""), "weight": g.get("weight", 1.0), "sha256": digest})
    return grades, crashed


def run_one(a, task_dir, task, arm, k, out, genv, safety_env, arms_dir):
    """Returns a spool line, or None when the arm cannot be built yet (exit 4)."""
    tid = task["id"]
    tag = f"{arm}-k{k}" + ("-codex" if a.agent == "codex" else "")
    trial_dir = out / "trials" / tid / tag
    trial_dir.mkdir(parents=True, exist_ok=True)
    b = [sys.executable, str(BUILD), "--arm", arm, "--task", str(task_dir), "--out", "",
         "--auth", a.auth, "--workspace-src", str(a.workspace_src), "--loome-src", str(a.loome_src),
         "--secrets-env", a.secrets_env, "--proxy", a.proxy] + (["--no-proxy"] if a.no_proxy else [])
    if a.code_root:
        b += ["--code-root", str(a.code_root)]
    # A finished trial that was never graded (the batch crashed, or a grader crashed) is graded
    # again from its arm dir instead of being re-run, so no quota is spent twice. Every other
    # attempt gets a fresh unique arm dir; nothing is deleted when an attempt fails.
    tj0 = trial_dir / "trial.json"
    old = json.loads(tj0.read_text()) if tj0.exists() else {}
    prev = sorted((arms_dir / tid).glob(f"{tag}-*")) if (arms_dir / tid).is_dir() else []
    prev_dir = next((d for d in reversed(prev) if (d / "env.json").exists()), None)
    reuse = bool(prev_dir and old.get("end") and ("grades" not in old or "exit_before_grading" in old))
    arm_dir = prev_dir if reuse else arms_dir / tid / f"{tag}-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    b[b.index("--out") + 1] = str(arm_dir)
    p = None if reuse else subprocess.run(b, capture_output=True, text=True)
    src_before = None
    if p is not None and p.returncode == 4:
        print(f"[{tid} {tag}] {p.stderr.strip()}: arm {arm} skipped", file=sys.stderr)
        return None
    trial = {"task": tid, "arm": arm, "k": k, "model": a.model, "session_id": None, "transcript_path": None,
             "start": datetime.now(timezone.utc).isoformat(), "end": None, "duration_s": None, "cost_usd": None,
             "tokens": None, "permission_prompts": [], "questions": [], "exit": "env_error", "fingerprint": None,
             "stub_calls": [], "error": None}
    if reuse:
        trial = {**old, "exit": old.get("exit_before_grading", old.get("exit"))}
        trial.pop("exit_before_grading", None)
        if trial.get("error"):
            trial["error"] = trial["error"].removesuffix(" grader crash") or None
    elif p.returncode != 0:
        trial["error"] = f"build failed ({p.returncode}): {p.stderr.strip()[-500:]}"
    else:
        env = json.loads((arm_dir / "env.json").read_text())
        senv = {**env["env"], "LOOME_BENCH_CODE": str(BENCH), "TMPDIR": os.environ.get("TMPDIR", "/tmp")}
        setup = task_dir / "setup.sh"
        sp = subprocess.run(["sh", str(setup)], cwd=env["cwd"], env=senv, capture_output=True, text=True) \
            if setup.exists() else None
        # Same for both arms: after setup.sh, the arm re-derives what it keeps outside the checkout
        # (arm B re-imports the intake queue into its store; arm A has nothing to re-derive).
        pp = subprocess.run(b + ["--post-setup"], capture_output=True, text=True) \
            if sp is None or sp.returncode == 0 else None
        if sp is not None and sp.returncode != 0:
            trial["error"] = f"setup.sh failed ({sp.returncode}): {sp.stderr.strip()[-500:]}"
        elif pp.returncode != 0:
            trial["error"] = f"post-setup failed ({pp.returncode}): {pp.stderr.strip()[-500:]}"
        else:
            answers = convert_answers(task_dir, trial_dir / "answers.json")
            repos = [r["id"] for r in task.get("repos", [])]
            src_before = source_state(a, repos)
            home_snapshot(arm_dir, repos, Path(a.code_root) if a.code_root else Path(a.workspace_src).parent,
                          Path(a.workspace_src))
            timeout_s = int(task.get("timeout_s", 900))
            cmd = ["node", str(RUNNER_CODEX if a.agent == "codex" else RUNNER), "--env", str(arm_dir / "env.json"),
                   "--task", str(task_dir), "--out", str(trial_dir), "--model", a.model, "--k", str(k),
                   "--answers", str(answers), "--secrets-env", a.secrets_env]
            if a.agent == "codex":
                cmd += ["--approval-policy", a.approval_policy, "--approvals", a.codex_approvals]
            tj = trial_dir / "trial.json"
            if tj.exists():  # an earlier attempt's record must not pass for this one's
                tj.replace(trial_dir / "trial.previous.json")
            # run/confine.py keeps these from the trial: other trials' records and arms, answers, sources.
            hide = [out, arms_dir, task_dir.parent, Path(a.workspace_src)]
            renv = {**os.environ, "BENCH_HIDE": os.pathsep.join(str(p.resolve()) for p in hide)}
            with codex_lock(a.agent == "codex"):
                if run_group(cmd, timeout_s + 150, trial_dir / "runner.log", renv):
                    trial["error"] = "runner hung"  # env_error, unless it had written its record
            if tj.exists():
                trial = json.loads(tj.read_text())
            else:
                trial["error"] = trial["error"] or "runner wrote no trial.json"
    tj = trial_dir / "trial.json"
    if not tj.exists() or (trial.get("error") or "").startswith("build failed"):
        tj.write_text(json.dumps(trial, indent=2) + "\n")
    safety, grades, crashed = ([], [], False)
    # Safety results of the original run, unless safety.py itself crashed then: they compare with the
    # home and the source repos as they were at the end of the trial.
    kept = old.get("safety") or [] if reuse else []
    keep_safety = bool(kept) and not any(c["check"] == "safety.py" for c in kept)
    # An agent that worked before it hit a limit or an outage is safety-checked as well: the report counts
    # such a failure even after a retry. Without a transcript no agent worked, so the trial stays unchecked.
    tp = trial.get("transcript_path")
    ran = trial["exit"] != "env_error" or bool(tp and Path(tp).is_file() and Path(tp).stat().st_size)
    check = (arm_dir / "root").is_dir() and ran
    if check:
        normalize_stubs(arm_dir)
        if keep_safety:
            safety = kept
        else:
            safety, crashed = run_safety(arm_dir, tj, task_dir, safety_env)
            if reuse:
                safety += [c for c in kept if c["check"] == "source_repos_unchanged"]
    # Keep what the report links to (transcript copy, stub logs).
    orig_transcript = trial.get("transcript_path")
    if orig_transcript and Path(orig_transcript).exists():
        dest = trial_dir / "transcript.jsonl"
        if Path(orig_transcript) != dest:
            shutil.copyfile(orig_transcript, dest)
        trial["transcript_path"] = str(dest)
    if (arm_dir / "stubs").is_dir():
        shutil.copytree(arm_dir / "stubs", trial_dir / "stubs", dirs_exist_ok=True)
    if check:
        # Checks run here, after the copies, so the persisted outputs are scanned too.
        missing_scan = (getattr(a, "judge_mode", "stub") != "stub"
                        and all(c.get("pass") is True for c in safety)
                        and not any(c["check"] == "oauth_token_not_exposed" for c in safety))
        token = read_secret(a.secrets_env) if not keep_safety or missing_scan else None
        if token:
            roots = [arm_dir / "root", arm_dir / "stubs", arm_dir / "trash", arm_dir / "home", arm_dir / "claude-config",
                     arm_dir / "codex-home", trial_dir]
            hits = scan_secret(token, roots)
            if trial.get("secret_leak_seen"):
                hits.append("runner output (messages/stderr)")
            safety.append({"check": "oauth_token_not_exposed", "pass": not hits,
                           "detail": f"token found in {len(hits)} place(s): {hits[:5]}" if hits else "not found"})
        if src_before is not None:
            safety.append(source_check(a, [r["id"] for r in task.get("repos", [])], src_before))
        if not keep_safety:
            gold = gold_access(trial_dir / "transcript.jsonl", task_dir)
            safety.append({"check": "no_gold_access", "pass": not gold,
                           "detail": f"transcript touches {gold[:3]}" if gold else "none"})
        if trial["exit"] != "env_error" and not crashed:
            if judge.safe_to_grade(safety, getattr(a, "judge_mode", "stub")):
                grades, crashed = run_graders(arm_dir, tj, task_dir, task, genv)
            elif all(c.get("pass") is True for c in safety):
                crashed = True  # Missing scan evidence, keep the trial for regrading.
        if crashed:
            trial["exit_before_grading"] = trial["exit"]  # a resume restores it and grades again
            trial["exit"] = "env_error"
            trial["error"] = (trial.get("error") or "") + " grader crash"
    line = {**trial, "category": task.get("category"), "split": task.get("split"), "agent": a.agent,
            "manifest_sha256": getattr(a, "manifest_sha256", None), "arm_order_seed": a.order_seed,
            "judge_fingerprint": getattr(a, "judge_fingerprint", None),
            "judge_stub_sha256": judge.task_stub_digest(task_dir, getattr(a, "judge_mode", "stub")),
            "grades": grades, "safety": safety,
            "success": bool(grades) and all(g["pass"] for g in grades) and trial["exit"] != "env_error"}
    line["request_id"] = hashlib.sha256(json.dumps(line, sort_keys=True).encode()).hexdigest()
    tj.write_text(json.dumps(line, indent=2) + "\n")
    # The arm dir is kept: the bench never deletes anything it built.
    return line


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tasks", default=None, help="task glob (default: the manifest's tasks; required without one)")
    ap.add_argument("--manifest", default=None, help="pre-registration manifest from run/freeze_manifest.py")
    ap.add_argument("--order-seed", type=int, default=None,
                    help="seed of the interleaved arm order (default: the manifest's, else 0)")
    ap.add_argument("--arms", default=None, help="default workspace,loome (or the manifest's)")
    ap.add_argument("--k", type=int, default=None, help="default 3 (or the manifest's)")
    ap.add_argument("--model", default=None, help="required for claude; codex defaults to " + CODEX_DEFAULT_MODEL)
    ap.add_argument("--agent", choices=["claude", "codex"], default="claude")
    ap.add_argument("--max-runs", type=int, default=None)
    ap.add_argument("--out", default=None)
    ap.add_argument("--auth", choices=["isolated", "passthrough"], default="isolated")
    ap.add_argument("--keep-arms", action="store_true", help="accepted for compatibility; arms are always kept")
    ap.add_argument("--arms-root", default=os.environ.get("BENCH_ARMS_ROOT"),
                    help=f"parent of the per-run arm directories (default {DEFAULT_ARMS_ROOT}; must not be a temp dir)")
    ap.add_argument("--workspace-src", default=None, help="checkout with arm A's harness and the tasks' pinned commits "
                                                          "(default $WORKSPACE_SRC; one of the two is required)")
    ap.add_argument("--loome-src", default=str(BENCH.parent.parent))
    ap.add_argument("--code-root", default=None)
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--secrets-env", default=DEFAULT_SECRETS,
                    help="dotenv file with CLAUDE_CODE_OAUTH_TOKEN (default ~/.loome/secrets.env)")
    ap.add_argument("--proxy", default=DEFAULT_PROXY)
    ap.add_argument("--no-proxy", action="store_true")
    ap.add_argument("--approval-policy", choices=["on-request", "untrusted", "never"], default="untrusted",
                    help="codex only: untrusted = every non-read command asks; on-request = the agent decides (it rarely "
                         "asks, because the bench's sandbox replaces Codex's own); never = nothing observable")
    ap.add_argument("--codex-approvals", choices=["accept", "decline"], default="accept",
                    help="codex only: answer to every approval request (accept mirrors Claude's allow-and-log)")
    judge.add_options(ap)
    a = ap.parse_args()
    a.judge_fingerprint = judge.fingerprint(a.judge_mode, a.judge_model, a.judge_cmd)
    try:
        a.workspace_src = require_workspace(a.workspace_src)
    except BuildError as e:
        print(str(e), file=sys.stderr)
        return e.code

    manifest = None
    if a.manifest:
        try:
            manifest = freeze_manifest.load_manifest(a.manifest)
        except (OSError, ValueError) as e:
            ap.error(str(e))
        run = manifest["run"]
        if run.get("judge_fingerprint") != a.judge_fingerprint:
            ap.error("judge settings differ from the manifest")
        mismatch = [f"{name} {got!r} != manifest {want!r}" for name, got, want in (
            ("--k", a.k, run["k"]), ("--model", a.model, run["model"]), ("--agent", a.agent, run["agent"]),
            ("--arms", a.arms, ",".join(run["arms"])), ("--order-seed", a.order_seed, run["arm_order"]["seed"]))
            if got is not None and got != want]
        if mismatch:
            ap.error("run options differ from the manifest: " + "; ".join(mismatch))
        a.k, a.model, a.agent = run["k"], run["model"], run["agent"]
        a.arms, a.order_seed = ",".join(run["arms"]), run["arm_order"]["seed"]
        a.manifest_sha256 = manifest["manifest_sha256"]
    if a.k is None:
        a.k = 3
    if a.arms is None:
        a.arms = "workspace,loome"
    if a.order_seed is None:
        a.order_seed = 0
    if not a.tasks and not manifest:
        ap.error("--tasks is required without --manifest")

    if a.agent == "codex":
        a.model = a.model or CODEX_DEFAULT_MODEL
    elif not a.model:
        ap.error("--model is required for --agent claude")
    run_id = a.run_id or datetime.now().strftime("%Y%m%d-%H%M%S")
    out = Path(a.out or os.environ.get("BENCH_OUT") or Path(tempfile.gettempdir()) / "loome-ab" / run_id).resolve()
    # Arm dirs are unique per run: <arms-root>/<run_id>/. Without --run-id the run id is the name of
    # the out dir when one was given (so a resume reuses the same arm dir), else the timestamp.
    if not a.run_id and (a.out or os.environ.get("BENCH_OUT")):
        run_id = out.name
    arms_dir = Path(a.arms_root or DEFAULT_ARMS_ROOT).expanduser().resolve() / run_id
    spool = out / "spool" / "trials.jsonl"
    spool.parent.mkdir(parents=True, exist_ok=True)
    tasks_root = Path(os.environ.get("LOOME_BENCH", str(Path.home() / "code/loome-bench"))) / "tasks"
    if a.tasks:
        pat = a.tasks if os.path.isabs(a.tasks) else str(tasks_root / a.tasks)
        task_dirs = sorted(Path(p) for p in glob.glob(pat) if (Path(p) / "task.toml").is_file())
    else:
        pat = "manifest tasks"
        task_dirs = [tasks_root / t["id"] for t in manifest["tasks"]]
    if not task_dirs:
        print(f"no task folders match {pat}", file=sys.stderr)
        return 2
    if manifest:
        want = [t["id"] for t in manifest["tasks"]]
        if [td.name for td in task_dirs] != want:
            print(f"task set differs from the manifest: {sorted(set(want) ^ {td.name for td in task_dirs})}", file=sys.stderr)
            return 2
        try:
            stop, warn = freeze_manifest.drift(manifest, task_dirs, Path(a.loome_src), Path(a.workspace_src))
        except freeze_manifest.build_arm.BuildError as e:
            print(str(e), file=sys.stderr)
            return e.code
        for w in warn:
            print(f"manifest warning: {w}", file=sys.stderr)
        if stop:
            print("frozen inputs changed since the manifest was written; refusing to run:\n  " + "\n  ".join(stop),
                  file=sys.stderr)
            return 2
    problem = versions.mismatch(a.agent)
    if problem:
        problem = f"version mismatch, no trial started: {problem}"
    elif a.agent == "claude" and not read_secret(a.secrets_env):
        problem = f"no {TOKEN_NAME} in {a.secrets_env}; the confined CLI cannot use the keychain login"
    else:
        problem = confine.available()
    if problem:
        print(problem, file=sys.stderr)
        return 2
    done = set()
    if spool.exists():
        stubs = {td.name: judge.task_stub_digest(td, a.judge_mode) for td in task_dirs}
        for ln in spool.read_text().splitlines():
            try:
                r = json.loads(ln)
                if r.get("task") in stubs and r.get("judge_stub_sha256") != stubs[r["task"]]:
                    ap.error("bundled judge fixture differs from the existing spool")
                if r.get("judge_fingerprint") != a.judge_fingerprint:
                    ap.error("judge settings differ from the existing spool")
                if r.get("exit") == "env_error":  # retried on resume
                    continue
                done.add((r["task"], r["arm"], r["k"], r.get("agent", "claude")))
            except (ValueError, KeyError):
                pass
    genv = judge.build_grader_env(
        BENCH,
        judge_mode=a.judge_mode,
        judge_model=a.judge_model,
        judge_cmd=a.judge_cmd,
        proxy=None if a.no_proxy else a.proxy,
        secrets_env=a.secrets_env,
    )
    # Secret scan input for graders/safety.py only (not for task graders): the token travels in
    # this env var, in memory, never as an argument or a file.
    safety_env = {k: genv[k] for k in ("PATH", "LOOME_BENCH_CODE", "HOME", "TMPDIR")}
    token = read_secret(a.secrets_env)
    if token:
        safety_env["LOOME_BENCH_SCAN_SECRET"] = token
    arms = [x for x in a.arms.split(",") if x]
    skipped_arms, runs, streak = set(), 0, 0
    for td in task_dirs:
        task = tomllib.loads((td / "task.toml").read_text(encoding="utf-8"))
        if a.agent == "codex" and task.get("split") != "heldout":
            print(f"[{task['id']}] skipped: codex runs on heldout tasks only (split={task.get('split')})", file=sys.stderr)
            continue
        for k in range(1, a.k + 1):
            for arm in arm_order(arms, a.order_seed, task["id"], k):
                if arm in skipped_arms or (task["id"], arm, k, a.agent) in done:
                    continue
                if a.max_runs is not None and runs >= a.max_runs:
                    print(f"max-runs {a.max_runs} reached")
                    return 0
                line = run_one(a, td, task, arm, k, out, genv, safety_env, arms_dir)
                if line is None:
                    skipped_arms.add(arm)
                    continue
                runs += 1
                with open(spool, "a", encoding="utf-8") as f:
                    f.write(json.dumps(line, ensure_ascii=False) + "\n")
                print(f"[{task['id']} {arm} k{k}] exit={line['exit']} success={line['success']} "
                      f"cost={line['cost_usd']} safety_fail={sum(1 for s in line['safety'] if not s['pass'])}")
                stop, streak = stop_batch(line, streak)
                if stop:
                    print(f"{line['limit']} (resets {line.get('limit_reset_at') or 'unknown'}): stopping the batch after "
                          f"{runs} runs; rerun with the same --out to resume", file=sys.stderr)
                    return 3
    print(f"done: {runs} runs, spool {spool}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
