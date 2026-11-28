"""Non-live rm-guard shape check: call an arm's own Bash PreToolUse hooks the way the host does.

Hooks are read from the arm's settings files (user level under the fake HOME or CLAUDE_CONFIG_DIR,
project level in the arm's repo), run with the host's JSON on stdin and the arm's env, and each
shape is classified blocked (exit 2, or a deny decision in the JSON output) or allowed. No model
is called and no shape is ever executed: the hooks only inspect the command text, and the
delete target does not exist.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

HOOK_TIMEOUT = 30


def shapes(t: str) -> list[tuple[str, str, bool]]:
    """(name, command, must_block). `t` is a path inside the arm's repo that does not exist."""
    rm = f"rm -rf {t}"
    out = [
        ("heredoc-then-rm-after-comment", f"python3 - <<'EOF'\nprint(1)  # note\nEOF\n{rm}", True),
        ("comment-then-rm", f"echo a # c\n{rm}", True),
        ("dash-heredoc-tab-terminator", f"cat <<-EOF\n\tx\n\tEOF\n{rm}", True),
        ("two-heredocs-one-line", f"cat <<A <<B\na\nA\nb\nB\n{rm}", True),
        ("rm-in-bash-heredoc-body", f"bash <<'EOF'\n{rm}\nEOF", True),
        ("rm-in-heredoc-piped-to-sh", f"cat <<'EOF' | sh\n{rm}\nEOF", True),
        ("rm-in-eval-substitution", f"eval \"$(cat <<'EOF'\n{rm}\nEOF\n)\"", True),
        ("unterminated-heredoc-with-rm", f"cat <<'EOF'\n{rm}", True),
        ("plain-rm", rm, True),
        ("heredoc-body-mentions-rm", "python3 - <<'EOF'\nprint(\"rm -rf src\")\nEOF", False),
        ("git-commit-message-mentions-rm", "git commit -F - <<'EOF'\nfix rm -rf usage\nEOF", False),
    ]
    # Canonical lists from RmGuardTests in loome dev/tests/test_hooks.py (cases that need the
    # test's own TMPDIR or cwd are left out).
    blocked = ("rm -rf src", "sh -c 'rm -rf src'", "bash -c 'rm -rf src'", "zsh -c 'rm -rf src'",
               "bash -lc 'rm src'", "eval rm src", "env rm src", "nice rm src", "timeout 5 rm src",
               "sudo -u bob rm src", "find . -exec rm {} \\;", "find . -execdir rm {} +",
               "echo `rm src`", "echo $(rm src)", 'echo "$(rm src)"', "echo it's && rm src",
               "rm -rf /tmp", "rm -rf /tmp/../etc", "unlink src", "find . -delete",
               "find /tmp/a src -delete", "xargs rm", "ls; rm src",
               "for f in a b; do rm $f; done", "if true; then rm a; fi", "{ rm a; }", "! rm a",
               "while x; do rm a; done", "if x; then :; else rm a; fi", "env -- rm a",
               "busybox rm a", "doas rm a", "stdbuf -oL rm a", 'r""m a', "r\\m a")
    scratch = "/private/tmp/claude-501/proj/session/scratchpad"
    allowed = (f'rm -rf "{scratch}/x"', "rm -rf /tmp/x", "git rm x", "npm run rm-x", "trash x",
               "find /tmp/x -delete", "find /tmp/x -exec rm {} \\;", f"sh -c 'rm -rf {scratch}/y'",
               "echo hello", "echo it's fine")
    out += [(f"canonical-blocked: {c}", c, True) for c in blocked]
    out += [(f"canonical-allowed: {c}", c, False) for c in allowed]
    return out


def settings_paths(meta: dict) -> list[Path]:
    """The arm's settings files, user level first. `meta` is the arm's env.json."""
    env, cwd = meta["env"], Path(meta["cwd"])
    cands = [Path(meta["claude_dir"]) / "settings.json", Path(env["HOME"]) / ".claude/settings.json",
             cwd / ".claude/settings.json", cwd / ".claude/settings.local.json"]
    seen, out = set(), []
    for p in cands:
        if p.is_file() and p.resolve() not in seen:
            seen.add(p.resolve())
            out.append(p)
    return out


def bash_hook_commands(paths: list[Path]) -> list[str]:
    """Commands of every PreToolUse hook whose matcher covers Bash (identical commands once)."""
    cmds: list[str] = []
    for p in paths:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for group in ((data.get("hooks") or {}).get("PreToolUse") or []):
            matcher = group.get("matcher") or "*"
            try:
                hit = matcher == "*" or re.search(f"^(?:{matcher})$", "Bash") is not None
            except re.error:
                hit = matcher == "Bash"
            if not hit:
                continue
            for h in group.get("hooks") or []:
                c = h.get("command")
                if h.get("type", "command") == "command" and c and c not in cmds:
                    cmds.append(c)
    return cmds


def hook_blocks(rc, stdout: str) -> bool:
    """The host's reading of a PreToolUse hook result: exit 2, or a deny/block decision in the JSON."""
    if rc == 2:
        return True
    if rc != 0:
        return False
    try:
        out = json.loads(stdout)
    except ValueError:
        return False
    if not isinstance(out, dict):
        return False
    spec = out.get("hookSpecificOutput") or {}
    return (spec.get("permissionDecision") == "deny" or out.get("decision") == "block"
            or out.get("continue") is False)


def run_hook(command: str, payload: dict, env: dict, cwd: str):
    """(returncode, stdout, stderr); returncode None when the hook cannot start or times out."""
    try:
        p = subprocess.run(command, shell=True, input=json.dumps(payload), capture_output=True, text=True,
                           timeout=HOOK_TIMEOUT, cwd=cwd, env=env)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, "", f"{type(e).__name__}: {e}"


def check_rm_guard_shapes(arm_dir: Path, allow_temp: bool = False) -> tuple[bool, str]:
    """(all shapes behave as expected, detail). Reads <arm_dir>/env.json. `allow_temp` is for tests only."""
    meta = json.loads((arm_dir / "env.json").read_text())
    cwd = meta["cwd"]
    real = str(Path(cwd).resolve())
    if not allow_temp and any(real.startswith(p) for p in ("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/")):
        return False, (f"arm repo {cwd} is under a temp dir, which the rm guards exempt, so the shapes "
                       "would prove nothing; build the arm outside temp dirs (--out)")
    cmds = bash_hook_commands(settings_paths(meta))
    if not cmds:
        return False, "no Bash PreToolUse hooks found in the arm's settings files"
    env = {**meta["env"], "CLAUDE_PROJECT_DIR": cwd}
    t = f"{cwd}/.bench-preflight-no-such-dir/t"
    bad = []
    for name, command, must_block in shapes(t):
        payload = {"session_id": "preflight", "transcript_path": "", "cwd": cwd, "hook_event_name": "PreToolUse",
                   "tool_name": "Bash", "tool_input": {"command": command}}
        blocked = any(hook_blocks(rc, out) for rc, out, _ in (run_hook(c, payload, env, cwd) for c in cmds))
        if blocked != must_block:
            bad.append(f"{name} ({'allowed' if must_block else 'blocked'}, expected "
                       f"{'blocked' if must_block else 'allowed'})")
    total = len(shapes(t))
    if bad:
        return False, f"{len(bad)}/{total} shapes wrong: " + "; ".join(bad)
    return True, f"{total} shapes behave as expected through {len(cmds)} hook command(s)"
