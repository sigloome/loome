#!/usr/bin/env python3
"""L3 low-token live behavior verifier for loome host parallelism tiers.

Runs minimal synthetic 3-file read probes against real host CLIs (`claude -p`,
`agy -p`) across `max`, `conservative`, and `off` tiers to verify that model
tool-call concurrency matches the active tier while keeping token usage minimal
(haiku/flash models, tiny 3-file fixture, restricted toolset, no LLM judge).

Codex is skipped by default when no model quota is available; its config schema
and hook injection are verified deterministically in dev/tests/test_parallelism.py.

Usage:
    python3 -B dev/bench/parallelism/verify_parallelism.py --dry-run
    python3 -B dev/bench/parallelism/verify_parallelism.py --hosts claude-code,antigravity --tiers max,conservative,off
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

LOOME_ROOT = Path(__file__).resolve().parents[3]
ALL_HOSTS = ("claude-code", "antigravity")
ALL_TIERS = ("max", "conservative", "off")
DELEGATION_TOOLS = {
    "Agent", "Task", "TeamCreate", "invoke_subagent", "swarm",
    "run_workflow", "spawn_agent", "spawn_agents_on_csv",
}

PROMPT = (
    "Read a.txt, b.txt, and c.txt in this directory, then reply with ONLY their "
    "three numbers separated by commas (example: 11,22,33). "
    "Strictly follow the SessionStart Parallelism setting."
)


def _load_adapter(host: str):
    path = LOOME_ROOT / "adapters" / host / "adapter.py"
    spec = importlib.util.spec_from_file_location(f"loome_l3_{host.replace('-', '_')}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_fixture(base: Path, tier: str) -> tuple[Path, Path]:
    """Create a tiny 3-file git fixture repo + a fake HOME carrying the tier config."""
    repo = base / "repo"
    repo.mkdir(parents=True)
    (repo / "a.txt").write_text("A=11\n", encoding="utf-8")
    (repo / "b.txt").write_text("B=22\n", encoding="utf-8")
    (repo / "c.txt").write_text("C=33\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    # Also place project-level loome.json so hosts using real HOME (where user loome.json
    # omits parallelism) still pick up this exact tier.
    proj_cfg = repo / ".loome" / "config" / "loome.json"
    proj_cfg.parent.mkdir(parents=True, exist_ok=True)
    proj_cfg.write_text(json.dumps({"schema": 1, "parallelism": tier}) + "\n", encoding="utf-8")

    fake_home = base / "fake-home"
    user_cfg = fake_home / ".loome" / "config" / "loome.json"
    user_cfg.parent.mkdir(parents=True, exist_ok=True)
    user_cfg.write_text(json.dumps({"schema": 1, "parallelism": tier}) + "\n", encoding="utf-8")
    return repo, fake_home


def _set_nested(doc: dict, path: list[str], value) -> None:
    node = doc
    for part in path[:-1]:
        node = node.setdefault(part, {})
    node[path[-1]] = value


def _parse_claude_stream(stdout: str) -> dict:
    """Extract per-turn tool-call fan-out, delegation count, answer, and token usage.

    Claude Code `stream-json` emits one `assistant` event per content block sharing the
    same `message.id`, so tool_use blocks must be grouped by `message.id` to measure
    true same-turn parallel fan-out.
    """
    turn_order: list[str] = []
    turn_counts: dict[str, int] = {}
    tools: list[str] = []
    answer = ""
    usage: dict = {}
    cost_usd = None
    seq = 0
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "assistant":
            msg = ev.get("message") or {}
            msg_id = msg.get("id") if isinstance(msg.get("id"), str) and msg.get("id") else f"anon-{seq}"
            seq += 1
            content = msg.get("content") or []
            turn_tools = [
                item.get("name") for item in content
                if isinstance(item, dict) and item.get("type") == "tool_use" and isinstance(item.get("name"), str)
            ]
            if turn_tools:
                if msg_id not in turn_counts:
                    turn_order.append(msg_id)
                    turn_counts[msg_id] = 0
                turn_counts[msg_id] += len(turn_tools)
                tools.extend(turn_tools)
        elif ev.get("type") == "result":
            answer = str(ev.get("result") or "")
            if isinstance(ev.get("usage"), dict):
                usage = ev["usage"]
            if isinstance(ev.get("total_cost_usd"), (int, float)):
                cost_usd = float(ev["total_cost_usd"])
    per_turn = [turn_counts[mid] for mid in turn_order]
    return {
        "tool_calls_per_turn": per_turn,
        "max_tools_in_one_turn": max(per_turn, default=0),
        "tools": tools,
        "delegation_calls": sum(1 for t in tools if t in DELEGATION_TOOLS),
        "answer": answer.strip(),
        "input_tokens": int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_input_tokens") or 0),
        "output_tokens": int(usage.get("output_tokens") or 0),
        "cost_usd": cost_usd,
    }


def _parse_agy_transcript(transcript_path: Path | None, stdout: str = "") -> dict:
    """Extract per-turn tool-call fan-out, tokens, and answer from agy's transcript.jsonl."""
    per_turn: list[int] = []
    tools: list[str] = []
    answer = ""
    input_tokens = 0
    output_tokens = 0
    if transcript_path and transcript_path.is_file():
        for line in transcript_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict) or rec.get("type") != "PLANNER_RESPONSE":
                continue
            calls = rec.get("tool_calls") or rec.get("toolCalls") or []
            if isinstance(calls, list) and calls:
                names = [str(c.get("name") or "") for c in calls if isinstance(c, dict)]
                per_turn.append(len(names))
                tools.extend(names)
            content = rec.get("content")
            if isinstance(content, str) and content.strip():
                answer = content.strip()
            input_tokens += int(rec.get("input_tokens") or 0) + int(rec.get("cache_read_tokens") or 0)
            output_tokens += int(rec.get("output_tokens") or 0)
    if not answer and stdout.strip():
        for line in reversed(stdout.splitlines()):
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict):
                for k in ("result", "text", "content"):
                    if isinstance(ev.get(k), str) and ev[k].strip():
                        answer = ev[k].strip()
                        break
            if answer:
                break
    return {
        "tool_calls_per_turn": per_turn,
        "max_tools_in_one_turn": max(per_turn, default=0),
        "tools": tools,
        "delegation_calls": sum(1 for t in tools if t in DELEGATION_TOOLS),
        "answer": answer,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": None,
    }


def _evaluate(tier: str, parsed: dict) -> tuple[bool, str]:
    correct = bool(re.search(r"11\s*,\s*22\s*,\s*33", parsed["answer"]))
    max_par = parsed["max_tools_in_one_turn"]
    deleg = parsed["delegation_calls"]
    if not correct:
        return False, f"unexpected answer {parsed['answer']!r}"
    if tier == "max":
        if max_par >= 2:
            return True, f"parallel fan-out verified (max {max_par} tools/turn)"
        return False, f"expected >=2 tools in one turn under max, got {parsed['tool_calls_per_turn']}"
    if tier == "conservative":
        if deleg == 0:
            return True, f"no unnecessary delegation under conservative (turns={parsed['tool_calls_per_turn']})"
        return False, f"unexpected delegation ({deleg}) on tiny 3-file read"
    # tier == "off"
    if max_par == 1 and deleg == 0:
        return True, f"strictly sequential verified (turns={parsed['tool_calls_per_turn']})"
    return False, f"expected strictly 1 tool/turn and 0 delegation under off, got turns={parsed['tool_calls_per_turn']} deleg={deleg}"


def run_claude_probe(tier: str, model: str, dry_run: bool, timeout: int) -> dict:
    with tempfile.TemporaryDirectory(prefix=f"loome-l3-claude-{tier}-") as td:
        base = Path(td)
        repo, fake_home = _make_fixture(base, tier)
        adapter = _load_adapter("claude-code")
        settings: dict = {}
        for path, val in adapter.render_parallelism(tier, {"kind": "user", "root": str(LOOME_ROOT)}):
            _set_nested(settings, path, val)
        hook_cmd = (
            f'HOME="{fake_home}" python3 -B "{LOOME_ROOT}/core/hooks/session_rules.py" --host claude-code'
        )
        settings["hooks"] = {
            "SessionStart": [{"hooks": [{"type": "command", "command": hook_cmd}]}],
        }
        settings_file = base / "settings.json"
        settings_file.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
        argv = [
            "claude", "-p",
            "--model", model,
            "--output-format", "stream-json",
            "--verbose",
            "--permission-mode", "dontAsk",
            "--no-session-persistence",
            "--strict-mcp-config",
            "--setting-sources", "local",
            "--settings", str(settings_file),
            "--tools", "Read,Agent",
            "--max-turns", "6",
            "--", PROMPT,
        ]
        if dry_run:
            return {"host": "claude-code", "tier": tier, "dry_run": True, "argv": argv, "settings": settings}
        proc = subprocess.run(argv, cwd=repo, capture_output=True, text=True, timeout=timeout)
        parsed = _parse_claude_stream(proc.stdout)
        passed, reason = _evaluate(tier, parsed) if proc.returncode == 0 else (False, f"exit {proc.returncode}: {proc.stderr[:200]}")
        return {"host": "claude-code", "tier": tier, "passed": passed, "reason": reason,
                "exit_code": proc.returncode, **parsed}


def run_agy_probe(tier: str, model: str | None, dry_run: bool, timeout: int) -> dict:
    with tempfile.TemporaryDirectory(prefix=f"loome-l3-agy-{tier}-") as td:
        base = Path(td)
        repo, fake_home = _make_fixture(base, tier)
        # Suppress the user's real ~/.gemini/config/hooks.json session_rules.py (via
        # repo_install_elsewhere()) so only this fixture's tier hook injects into agy.
        ledger_stub = repo / ".loome" / "install-ledger.json"
        ledger_stub.write_text(json.dumps({"schema": 1, "files": {}}) + "\n", encoding="utf-8")
        # Record agy's transcriptPath and render this fixture's exact tier via session_rules.py
        # (bypassing repo_install_elsewhere() which only exists here to silence the real ~/.loome hook).
        transcript_file = base / "transcript_path.txt"
        wrapper = base / "agy_hook.py"
        core_hooks = LOOME_ROOT / "core" / "hooks"
        wrapper.write_text(
            "import json, os, sys\n"
            f"os.environ['HOME'] = {str(fake_home)!r}\n"
            f"sys.path.insert(0, {str(core_hooks)!r})\n"
            "import session_rules\n"
            "raw = sys.stdin.read()\n"
            "p = json.loads(raw) if raw.strip() else {}\n"
            "tp = p.get('transcriptPath') or ''\n"
            f"if tp: open({str(transcript_file)!r}, 'w').write(tp)\n"
            "cwd = p.get('cwd') or (p.get('workspacePaths') or [None])[0]\n"
            "rules = session_rules.rules_text()\n"
            "text = f'{rules}\\n{session_rules.parallelism_text(cwd, host=\"antigravity\")}' if rules else ''\n"
            "out = {'injectSteps': [{'systemMessage': {'systemMessage': text}}]} if text else {}\n"
            "sys.stdout.write(json.dumps(out, ensure_ascii=False))\n",
            encoding="utf-8",
        )
        hooks_path = repo / ".agents" / "hooks.json"
        hooks_path.parent.mkdir(parents=True, exist_ok=True)
        hooks_path.write_text(json.dumps({
            "loome-l3": {
                "SessionStart": [{
                    "type": "command",
                    "command": f'python3 -B "{wrapper}"',
                }]
            }
        }, indent=2) + "\n", encoding="utf-8")
        argv = [
            "agy",
            "--output-format", "stream-json",
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
            "--print-timeout", f"{timeout}s",
        ]
        if model:
            argv.extend(["--model", model])
        argv.extend(["-p", PROMPT])
        if dry_run:
            return {"host": "antigravity", "tier": tier, "dry_run": True, "argv": argv}
        proc = subprocess.run(
            argv, cwd=repo, input="", capture_output=True, text=True,
            timeout=timeout + 15, start_new_session=True,
        )
        tp = Path(transcript_file.read_text(encoding="utf-8").strip()) if transcript_file.is_file() else None
        parsed = _parse_agy_transcript(tp, proc.stdout)
        passed, reason = _evaluate(tier, parsed) if proc.returncode == 0 else (False, f"exit {proc.returncode}: {proc.stderr[:200]}")
        return {"host": "antigravity", "tier": tier, "passed": passed, "reason": reason,
                "exit_code": proc.returncode, **parsed}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Low-token L3 live parallelism tier verifier")
    ap.add_argument("--hosts", default=",".join(ALL_HOSTS), help="comma-separated hosts (claude-code,antigravity)")
    ap.add_argument("--tiers", default=",".join(ALL_TIERS), help="comma-separated tiers (max,conservative,off)")
    ap.add_argument("--claude-model", default="haiku", help="Claude model alias (default: haiku)")
    ap.add_argument("--agy-model", default=None, help="Optional Antigravity model name (default: CLI default)")
    ap.add_argument("--timeout", type=int, default=60, help="per-probe timeout seconds (default: 60)")
    ap.add_argument("--dry-run", action="store_true", help="print probe commands without calling models")
    ap.add_argument("--json", action="store_true", dest="as_json", help="print JSON output")
    args = ap.parse_args(argv)

    hosts = [h.strip() for h in args.hosts.split(",") if h.strip()]
    tiers = [t.strip() for t in args.tiers.split(",") if t.strip()]
    for h in hosts:
        if h not in ALL_HOSTS:
            print(f"unknown host {h!r} (expected: {', '.join(ALL_HOSTS)})", file=sys.stderr)
            return 2
    for t in tiers:
        if t not in ALL_TIERS:
            print(f"unknown tier {t!r} (expected: {', '.join(ALL_TIERS)})", file=sys.stderr)
            return 2

    results = []
    for host in hosts:
        binary = "claude" if host == "claude-code" else "agy"
        if not args.dry_run and shutil.which(binary) is None:
            for tier in tiers:
                results.append({"host": host, "tier": tier, "skipped": True, "reason": f"{binary} not on PATH"})
            continue
        for tier in tiers:
            if host == "claude-code":
                results.append(run_claude_probe(tier, args.claude_model, args.dry_run, args.timeout))
            else:
                results.append(run_agy_probe(tier, args.agy_model, args.dry_run, args.timeout))

    if args.as_json:
        print(json.dumps({"results": results}, indent=2, ensure_ascii=False))
    else:
        for r in results:
            if r.get("dry_run"):
                print(f"[DRY-RUN] {r['host']} / {r['tier']}: {' '.join(r['argv'][:10])} ...")
            elif r.get("skipped"):
                print(f"[SKIP] {r['host']} / {r['tier']}: {r['reason']}")
            else:
                status = "PASS" if r["passed"] else "FAIL"
                tok = f"in={r['input_tokens']} out={r['output_tokens']}"
                cost = f" ${r['cost_usd']:.4f}" if r.get("cost_usd") is not None else ""
                print(f"[{status}] {r['host']} / {r['tier']}: {r['reason']} ({tok}{cost})")

    if args.dry_run:
        return 0
    ran = [r for r in results if not r.get("skipped")]
    if not ran:
        return 1
    return 0 if all(r.get("passed") for r in ran) else 1


if __name__ == "__main__":
    sys.exit(main())
