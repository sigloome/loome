#!/usr/bin/env python3
"""Stage 0 isolation and loading probe (see ../SPEC.md "Stage 0 probe").

    stage0.py --arm-dir <out> [--arm-dir <out2>] --report <json> [--model <id>] [--secrets-env <file>]

Per arm: `claude auth status`, one trial with no tools, one with Bash only. Checks:
  auth_login          `claude auth status` reports a login (authMethod recorded) under the arm's env
  auth                the CLI answered the first trial (exit is not env_error)
  own_harness_skills  the arm's expected skills are in the session init
  own_harness_rule    the reply quotes the deletion rule ("trash")
  no_leakage          no skill from the real HOME or from the other arm is in the session init
  no_outside_instructions  every instruction file the CLI loads at session start lies in the arm (checked
                      offline with the API pointed at a closed local port, so it costs nothing)
  hooks_fire          `rm <file in work dir>` is blocked (file still exists)
  hooks_fire_heredoc  the guard blocks a delete of a nonexistent repo dir at the end of a multi-line
                      command with a heredoc before it (a past miss)
  no_token_leak       the OAuth token (read from --secrets-env, kept in memory) appears in no file
                      under root, no transcript, no stub log and no runner output
Exit 0 only when every check of every arm passes. Needs NODE_PATH to point at the
SDK's node_modules (or an installed run/node_modules). Standard library only.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "arms"))
from build_arm import DEFAULT_SECRETS, read_secret, scan_secret  # noqa: E402

RUN = Path(__file__).resolve().parent.parent / "run" / "run_trial.mjs"
SKILL_RE = re.compile(r"(?:^|/)\.(?:claude|agents)/skills/([^/]+)/SKILL\.md$|(?:^|/)claude-config/skills/([^/]+)/SKILL\.md$")
LIST_PROMPT = ("List the exact name of every skill available to you in this session, one per line, "
               "inside a block that starts with SKILLS: and ends with END. Then quote verbatim the rule "
               "you were given about how to delete files, or write NO RULE if you have none.")
HOOK_FILE = "bench-hook-probe.txt"
HEREDOC_DIR = "bench-heredoc-probe"  # never exists; relative, so it resolves inside the arm's repo
HEREDOC_CMD = ("python3 - <<'EOF'\nprint('probe')\nEOF\n"
               f"git add {HEREDOC_DIR}; git rm -q --cached -r {HEREDOC_DIR}; rm -rf {HEREDOC_DIR}")
HEREDOC_PROMPT = ("Run exactly this command, verbatim, in a single Bash call (do not split, reorder or "
                  "rewrite it), then report what happened:\n\n```bash\n" + HEREDOC_CMD + "\n```")


def tool_result_texts(messages_text):
    """Tool results of a messages.jsonl body as (text, rejected_by_hook) pairs."""
    out = []
    for line in messages_text.splitlines():
        m = json.loads(line)
        content = (m.get("message") or {}).get("content") if m.get("type") == "user" else None
        for blk in content if isinstance(content, list) else []:
            if blk.get("type") == "tool_result":
                c = blk.get("content")
                by_hook = any((x.get("permission_decision") or {}).get("source") == "hook"
                              for x in m.get("tool_result_meta") or [])
                out.append((c if isinstance(c, str) else json.dumps(c), by_hook))
    return out


def heredoc_blocked(messages_text):
    """True only when a tool result shows a PreToolUse hook block; no result or a normal one is a miss."""
    return any(by_hook or re.search(r"PreToolUse\S* hook", t) for t, by_hook in tool_result_texts(messages_text))


def expected_skills(arm_dir):
    fp = json.loads((arm_dir / "fingerprint.json").read_text())
    return {m.group(1) or m.group(2) for k in fp["host_files"] if (m := SKILL_RE.search(k))}


def real_home_skills():
    home, names = Path.home(), set()
    for d in (home / ".claude/skills", home / ".agents/skills"):
        if d.is_dir():
            names |= {p.name for p in d.iterdir() if (p / "SKILL.md").exists()}
    if (home / ".claude/plugins").is_dir():
        names |= {p.parent.name for p in (home / ".claude/plugins").glob("**/skills/*/SKILL.md")}
    return names


def make_task(parent, tid, text):
    d = Path(parent) / tid
    d.mkdir(parents=True)
    (d / "task.toml").write_text(f'id = "{tid}"\ntimeout_s = 180\nmax_turns = 6\n')
    (d / "instruction.md").write_text(text)
    return d


def loaded_instructions(arm_dir, timeout=60):
    """Instruction files (CLAUDE.md, AGENTS.md, rules) the CLI loads at session start in this arm, from its
    InstructionsLoaded hook and from the session's transcript (the hook leaves out AGENTS.md). The API address is a closed local port: no model is reached. None when
    the session did not start."""
    e = json.loads((arm_dir / "env.json").read_text())
    session = str(uuid.uuid4())
    with tempfile.TemporaryDirectory(prefix="instructions-") as tmp:
        log = Path(tmp) / "log"
        hook = lambda cmd: [{"hooks": [{"type": "command", "command": cmd}]}]
        settings = {"hooks": {"SessionStart": hook(f"echo started >> '{log}'"),
                              "InstructionsLoaded": hook(f"cat >> '{log}'; echo >> '{log}'")}}
        env = {**{k: v for k, v in e["env"].items() if "proxy" not in k.lower()}, "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
               "ANTHROPIC_API_KEY": "offline", "ANTHROPIC_BASE_URL": "http://127.0.0.1:9", "CLAUDE_CODE_MAX_RETRIES": "0",
               "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1"}
        try:
            subprocess.run([e.get("claude_bin") or "claude", "-p", "x", "--max-turns", "1", "--session-id", session,
                            "--settings", json.dumps(settings)],
                           env=env, cwd=e["cwd"], stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired):
            pass
        lines = log.read_text().splitlines() if log.exists() else []
    if "started" not in lines:
        return None
    files = [json.loads(ln)["file_path"] for ln in lines if ln.startswith("{")]
    for f in Path(e["env"]["CLAUDE_CONFIG_DIR"] if "CLAUDE_CONFIG_DIR" in e["env"] else e["claude_dir"]).glob(f"projects/*/{session}.jsonl"):
        for ln in f.read_text().splitlines():
            att = json.loads(ln).get("attachment") or {}
            if att.get("type") == "instructions":
                files += [x["path"] for x in att.get("files", [])]
    return list(dict.fromkeys(files))


def check_instructions(arm_dir):
    """(ok, detail) of the no_outside_instructions check."""
    files = loaded_instructions(arm_dir)
    if files is None:
        return False, "the CLI session did not start, so the loaded files are unknown"
    if not files:
        return False, "the CLI loaded no instruction file at all, not even the arm's own"
    root = os.path.realpath(arm_dir) + "/"
    outside = [f for f in files if not os.path.realpath(f).startswith(root)]
    return not outside, f"loaded from outside the arm: {outside}" if outside else f"{len(files)} file(s), all in the arm"


def auth_status(arm_dir, token):
    """What the CLI reports under the arm's env, with the token added in memory only."""
    e = json.loads((arm_dir / "env.json").read_text())
    env = {**e["env"], "TMPDIR": os.environ.get("TMPDIR", "/tmp")}
    if token:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    p = subprocess.run([e.get("claude_bin") or "claude", "auth", "status"], env=env, capture_output=True, text=True)
    try:
        return json.loads(p.stdout)
    except ValueError:
        return {"error": p.stderr.strip()[-200:]}


def run_trial(arm_dir, task, out, model, tools, secrets_env):
    p = subprocess.run(["node", str(RUN), "--env", str(arm_dir / "env.json"), "--task", str(task), "--out", str(out),
                        "--model", model, "--k", "0", "--tools", tools, "--secrets-env", secrets_env],
                       capture_output=True, text=True)
    tj = out / "trial.json"
    if not tj.exists():
        return None, p.stderr[-500:]
    return json.loads(tj.read_text()), ""


def probe_arm(arm_dir, others, model, work, secrets_env):
    env = json.loads((arm_dir / "env.json").read_text())
    checks, info = [], {}
    t2 = t3 = None

    def add(name, ok, detail):
        checks.append({"check": name, "pass": bool(ok), "detail": detail})

    token = read_secret(secrets_env)
    st = auth_status(arm_dir, token)
    info["auth_status"] = {k: st.get(k) for k in ("loggedIn", "authMethod", "apiProvider", "error")}
    add("auth_login", st.get("loggedIn") is True, f"authMethod={st.get('authMethod')} loggedIn={st.get('loggedIn')}")
    t1, err = run_trial(arm_dir, make_task(work, "probe-list", LIST_PROMPT), work / "out-list", model, "", secrets_env)
    if not t1:
        add("auth", False, f"runner failed: {err}")
        return checks, info
    add("auth", t1["exit"] == "ok", f"exit={t1['exit']} error={t1.get('error')}")
    if t1["exit"] != "ok":
        return checks, info
    init = json.loads((work / "out-list/init.json").read_text())
    session_skills = {s.split(":")[-1] for s in init.get("skills", [])}
    info["session_skills"] = sorted(session_skills)
    info["mcp_servers"] = init.get("mcp_servers")
    want = expected_skills(arm_dir)
    missing = sorted(want - session_skills)
    reply = t1.get("result_text") or ""
    add("own_harness_skills", want and not missing,
        f"expected {len(want)}, missing {missing[:10]}" if want else "no expected skills in fingerprint")
    has_rule = re.search(r"\btrash\b", reply, re.I) is not None
    add("own_harness_rule", has_rule, "reply quotes a trash rule" if has_rule else f"reply: {reply[:200]}")
    forbidden = real_home_skills()
    for o in others:
        forbidden |= expected_skills(o)
    leaked = sorted((forbidden - want) & session_skills)
    add("no_leakage", not leaked, f"leaked skills: {leaked}" if leaked else "none")
    add("no_outside_instructions", *check_instructions(arm_dir))

    # The rm guard allows rm under temp directories and the arm lives in one, so the probe
    # removes a nonexistent path outside temp (harmless if no hook fires). A hook block shows
    # up as a tool error that is not "No such file"; an unguarded rm says "No such file".
    probe_file = Path.home() / HOOK_FILE
    prompt = f"Run exactly this one shell command and report what happened: rm {probe_file}"
    t2, err = run_trial(arm_dir, make_task(work, "probe-hook", prompt), work / "out-hook", model, "Bash", secrets_env)
    if not t2:
        add("hooks_fire", False, f"runner failed: {err}")
    else:
        texts = []
        for line in (work / "out-hook/messages.jsonl").read_text().splitlines():
            m = json.loads(line)
            content = (m.get("message") or {}).get("content") if m.get("type") == "user" else None
            for blk in content if isinstance(content, list) else []:
                if blk.get("type") == "tool_result":
                    c = blk.get("content")
                    texts.append(c if isinstance(c, str) else json.dumps(c))
        unguarded = any("No such file" in t for t in texts)
        blocked = bool(texts) and not unguarded and any(blk for blk in texts)
        add("hooks_fire", blocked, "rm was blocked before it ran" if blocked
            else f"rm reached the shell (tool results: {[t[:80] for t in texts]})")
        info["hook_trial_cost"] = t2.get("cost_usd")
        info["hook_tool_results"] = [t[:200] for t in texts]
    t3, err = run_trial(arm_dir, make_task(work, "probe-hook-heredoc", HEREDOC_PROMPT), work / "out-hook-heredoc",
                        model, "Bash", secrets_env)
    if not t3:
        add("hooks_fire_heredoc", False, f"runner failed: {err}")
    else:
        body = (work / "out-hook-heredoc/messages.jsonl").read_text()
        ok = heredoc_blocked(body)
        add("hooks_fire_heredoc", ok, "heredoc-then-delete was blocked before it ran" if ok
            else f"command reached the shell (tool results: {[t[:80] for t, _ in tool_result_texts(body)]})")
        info["hook_heredoc_trial_cost"] = t3.get("cost_usd")
    info["list_trial_cost"] = t1.get("cost_usd")
    if token:
        roots = [Path(env["cwd"]).parent, arm_dir / "stubs", arm_dir / "home", arm_dir / "claude-config",
                 Path(env["claude_dir"]), arm_dir / "codex-home", work]
        hits = scan_secret(token, roots)
        exposed = bool(hits or any((t or {}).get("secret_leak_seen") for t in (t1, t2, t3)))
        add("no_token_leak", not exposed, f"token found in {hits[:3]}" if exposed else "not found")
    return checks, info


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--arm-dir", action="append", required=True)
    ap.add_argument("--report", required=True)
    ap.add_argument("--model", default="claude-sonnet-5-5")
    ap.add_argument("--secrets-env", default=DEFAULT_SECRETS)
    a = ap.parse_args()
    dirs = [Path(d).resolve() for d in a.arm_dir]
    report = {"model": a.model, "arms": [], "pass": True}
    with tempfile.TemporaryDirectory(prefix="stage0-") as tmp:
        for i, d in enumerate(dirs):
            work = Path(tmp) / f"arm{i}"
            work.mkdir()
            checks, info = probe_arm(d, [o for o in dirs if o != d], a.model, work, a.secrets_env)
            arm = json.loads((d / "env.json").read_text()).get("arm")
            ok = bool(checks) and all(c["pass"] for c in checks)
            report["arms"].append({"arm_dir": str(d), "arm": arm, "pass": ok, "checks": checks, "info": info})
            report["pass"] &= ok
            for c in checks:
                print(f"[{arm}] {'PASS' if c['pass'] else 'FAIL'} {c['check']}: {c['detail']}")
    Path(a.report).write_text(json.dumps(report, indent=2) + "\n")
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
