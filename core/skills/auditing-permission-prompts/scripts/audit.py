#!/usr/bin/env python3
"""Read-only multi-host audit of permission prompts and "continue" nudges.

Discovers host collectors under <loome>/adapters/*/permission_audit/collector.py,
classifies collected prompts and nudges with host-neutral rules, redacts secrets
and paths, and writes permissions.json and nudges.json to the output directory.
Never writes outside the output directory; never prints unredacted secrets.
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import importlib.util
import json
import math
import os
import re
import shlex
import statistics
import subprocess
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[3]
LOCAL_TZ = datetime.now().astimezone().tzinfo
HOST_ID = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

AUTH_HEADER = re.compile(r"(?i)\b(authorization\s*[:=]\s*[\"']?(?:bearer|basic|token)\s+)[^\s\"';,]+")
COOKIE_HEADER = re.compile(r"(?i)\b(cookie\s*[:=]\s*[\"']?)[^\r\n\"']+")
SECRET = re.compile(
    r"(?i)\b(token|secret|password|passwd|cookie|authorization|api[_-]?key|bearer)([\s=:\"']+)[^\s\"';,]+"
)
PREFIXED_SECRET = re.compile(r"\b(?:glpat|figd|ghp|gho|ghu|ghs|sk)-[A-Za-z0-9_\-]{8,}\b")
LONGHEX = re.compile(r"\b[A-Za-z0-9_\-]{32,}\b")
FRAC_SEC = re.compile(r"(\.\d{6})\d+")

NUDGE = re.compile(
    r"^\s*(继续|继续吧|接着|接着做|接着来|然后呢|好的?[，,]?\s*继续|嗯[，,]?继续|你停了|怎么停了|"
    r"go on|continue|keep going|carry on|proceed|ok,? continue|好|好的|可以|行|是的?|对|"
    r"yes|y|ok|okay|嗯|go|do it|做吧|开始吧|开始|执行吧|改吧|提交吧|可以的|没问题|1|ok 继续)"
    r"[。.!！~]*\s*$",
    re.I,
)
ASKS = re.compile(
    r"(要我继续|是否继续|要不要我|需要我.{0,12}吗|我可以.{0,20}吗|"
    r"shall I|should I|want me to|would you like me|do you want me|let me know if|"
    r"确认后|等你确认|你确认|请确认)",
    re.I,
)
USER_ACT = re.compile(
    r"(告诉我|告诉我一声|好了之后|之后告诉|tell me|let me know when|reply|"
    r"登录|解锁|扫码|输入.{0,10}验证码|点.{0,6}(确定|允许)|unlock|log in|sign in)",
    re.I,
)
RO_MCP = re.compile(
    r"^(get|list|read|query|search|find|tabs_context|screenshot|health|whoami|help|guide|discover|describe|fetch|show)"
)
DENIED_RESULT = re.compile(
    r"doesn't want to proceed|was rejected|Permission to use|Operation not permitted|user declined|denied by user",
    re.I,
)
GIT_PREFIX = r"^git(?:\s+(?:-[Cc]\s+\S+|--git-dir(?:=\S+|\s+\S+)|--work-tree(?:=\S+|\s+\S+)|--no-pager|-p))*\s+"
GIT_PUSH_RE = re.compile(GIT_PREFIX + r"push\b")
GIT_RESET_HARD_RE = re.compile(GIT_PREFIX + r"reset\s+--hard\b")
GIT_DESTRUCTIVE_RE = re.compile(
    GIT_PREFIX
    + r"(?:checkout\s+(?:--(?:\s|$)|\.(?:\s|$)|-f\b|-B\b)|switch\s+(?:--discard-changes\b|-f\b|-C\b)"
    r"|branch\s+(?:-D\b|--delete\b)|worktree\s+remove\b)"
)
TEMP_TARGET_RE = re.compile(
    r"(?:^|/)(?:tmp|private/tmp|scratchpad|T|node_modules|dist|build|__pycache__|\.cache)(?:/|$)"
)


def default_project_root() -> str:
    """Git top-level of the current directory, else the current directory."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return os.getcwd()


def safe_within(path: Path, root: Path) -> bool:
    """True when path is a regular non-symlink file whose resolved location stays under root."""
    if path.is_symlink() or not path.is_file():
        return False
    try:
        return path.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


def make_redactor(home: str):
    """Return a redaction function bound to the given home directory."""
    home_variants = []
    if home:
        real_home = os.path.realpath(home)
        for h in sorted({home, real_home}, key=len, reverse=True):
            if h:
                home_variants.append(h)

    def redact(s: str | None, n: int = 160) -> str:
        text = s or ""
        # Replace home paths BEFORE LONGHEX so long home segments do not evade redaction.
        for h in home_variants:
            text = text.replace(h, "~")
        text = AUTH_HEADER.sub(r"\1<redacted>", text)
        text = COOKIE_HEADER.sub(r"\1<redacted>", text)
        text = SECRET.sub(r"\1\2<redacted>", text)
        text = PREFIXED_SECRET.sub("<secret>", text)
        text = LONGHEX.sub("<id>", text)
        text = re.sub(r"[\w.+-]+@[\w-]+\.[\w.]+", "<email>", text)
        text = re.sub(r"\b1[3-9]\d{9}\b", "<phone>", text)
        return text.replace("\n", " ⏎ ")[:n]

    return redact


def parse_iso(ts: str) -> datetime:
    norm = FRAC_SEC.sub(r"\1", ts.replace("Z", "+00:00"))
    dt = datetime.fromisoformat(norm)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=LOCAL_TZ)


def classify_nudge(
    txt: str,
    last_asst: str,
    last_tool_kind: str | None = None,
    last_wrap: dict | None = None,
) -> tuple[str, bool]:
    """Classify why a short user continuation message was sent."""
    cont_like = bool(re.search(r"继续|接着|continue|go on|keep going|停了|然后呢", txt, re.I))
    if re.search(r"limit|quota|rate.?limit|usage limit|额度", last_asst, re.I):
        why = "quota/limit"
    elif re.search(r"(error|failed|失败|报错|API Error)", last_asst[-300:], re.I):
        why = "error"
    elif re.search(
        r"(后台|background|等待.*完成|will notify|运行中|still running|回来后|结果回来|subagent|子 ?Agent)",
        last_asst[-400:],
        re.I,
    ):
        why = "background task"
    elif USER_ACT.search(last_asst[-400:]) or USER_ACT.search(str((last_wrap or {}).get("ask") or "")):
        why = "waited for user physical step"
    elif re.search(r"compact|summary of the conversation|上下文", last_asst[-300:], re.I):
        why = "compaction"
    elif last_wrap and last_wrap.get("ask"):
        why = "wrap_up ask (go-ahead)"
    elif ASKS.search(last_asst[-400:]):
        why = "asked to proceed in text"
    elif last_tool_kind in ("question", "plan"):
        why = "decision tool"
    elif cont_like:
        why = "stopped mid-task (no ask)"
    else:
        why = "short reply to question"
    return why, cont_like


def subcommands(s: str) -> list[str]:
    """Quote-aware split into simple commands, dropping leading VAR=value assignments."""
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                i += 1
                buf.append(s[i])
            elif ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(s[i + 1])
            i += 2
            continue
        if s[i : i + 2] in ("&&", "||"):
            parts.append("".join(buf))
            buf = []
            i += 2
            continue
        if ch in (";", "|", "\n"):
            parts.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    parts.append("".join(buf))
    out = []
    for part in parts:
        part = re.sub(r"^\s*(\w+=\S*\s+)*", "", part).strip()
        if part:
            out.append(part)
    return out


def _is_temp_rm_subcommand(sub: str, env_vars: dict[str, str]) -> bool:
    """True only when every non-flag path argument targets a temp/rebuildable dir without '..'."""
    expanded = sub
    for _ in range(2):
        expanded = re.sub(r"\$\{?(\w+)\}?", lambda m: env_vars.get(m.group(1), m.group(0)), expanded)
    try:
        tokens = shlex.split(expanded)
    except ValueError:
        tokens = expanded.split()
    if not tokens or tokens[0] != "rm":
        return False
    targets = []
    after_dd = False
    for tok in tokens[1:]:
        if not after_dd and tok == "--":
            after_dd = True
            continue
        if not after_dd and tok.startswith("-"):
            continue
        targets.append(tok)
    if not targets:
        return False
    for target in targets:
        if ".." in Path(target).parts or not TEMP_TARGET_RE.search(target):
            return False
    return True


def project_root_forms(root: str, home: str) -> str:
    """Spellings of the project root as it can appear in a command."""
    forms = [root]
    real_root = os.path.realpath(root)
    if real_root != root:
        forms.append(real_root)
    for h in {home, os.path.realpath(home)} if home else set():
        for r in list(forms):
            if r == h or r.startswith(h + "/"):
                rel = r[len(h):]
                forms += ["~" + rel, "$HOME" + rel]
    return "|".join(re.escape(x) for x in sorted(set(forms), key=len, reverse=True))


def build_syntax_patterns(project_root: str, home: str) -> list[tuple[str, str]]:
    """Most specific first; each maps to a rewrite in references/rubric.md."""
    home_prefixes = ["~/", r"\$HOME\b", "/Users/", "/home/"]
    if home:
        for h in {home, os.path.realpath(home)}:
            if h and not h.startswith(("/Users/", "/home/")):
                home_prefixes.append(re.escape(h.rstrip("/") + "/"))
    prefix_alt = "|".join(sorted(set(home_prefixes), key=len, reverse=True))
    return [
        ("heredoc / inline script", r"<<-?\s*['\"]?\w+|\bpython3?\s+(-I\s+)?-(\s|$)|\bnode\s+-e\b"),
        ("cd to variable path", r"\bcd\s+\"?\$"),
        ("brace/quote expansion", r"\$\{[^}]*['\"]|\{\s[^}]*;\s*\}"),
        ("command substitution", r"\$\(|`|\beval\b"),
        ("multi-line command", r"\n"),
        ("shell loop", r"\b(for|while)\b[^\n]*;\s*do\b"),
        (
            "path outside project",
            r"(?:^|[\s='\"])(?!(?:"
            + project_root_forms(project_root, home)
            + r")(?:/|$|\s|['\"]))(?:"
            + prefix_alt
            + r")",
        ),
    ]


def _parse_mcp_parts(tool: str) -> tuple[str, str]:
    if "__" in tool:
        parts = tool.split("__")
        if len(parts) >= 3:
            return parts[1], parts[-1]
        return parts[0], parts[-1]
    if "/" in tool:
        srv, name = tool.split("/", 1)
        return srv, name
    if ":" in tool:
        srv, name = tool.split(":", 1)
        return srv, name
    return "mcp", tool


def classify(rec: dict, syntax_patterns: list[tuple[str, str]]) -> tuple[str, str, str]:
    """Classify one prompt record into (kind, risk, mechanism)."""
    if rec.get("hint_kind") and rec.get("hint_risk") and rec.get("hint_mech"):
        return rec["hint_kind"], rec["hint_risk"], rec["hint_mech"]

    tk = rec.get("tool_kind") or "other"
    t = rec.get("tool") or ""
    c = rec.get("cmd") or ""
    mech_base = rec.get("mech_hint") or "builtin/other"

    if tk == "question":
        return "question tool", "C", "decision"
    if tk == "plan":
        return "plan approval", "C", "decision"
    if tk == "computer":
        return "computer-use grant", "C", "builtin:computer-use grant"
    if tk == "browser":
        act = t.split(":", 1)[1] if ":" in t else t
        return f"browser {act} (site grant)", "C", "builtin:browser site grant"
    if tk == "workflow":
        return "workflow launch", "C", "builtin:workflow"
    if tk == "mcp":
        srv, name = _parse_mcp_parts(t)
        ro = RO_MCP.match(name)
        if "mobile" in srv or "ios" in srv:
            return (
                f"mcp:{srv}:{'remote-device' if 'remote' in name else name}",
                "C" if "remote" in name else "B",
                "mcp",
            )
        return f"mcp:{srv}:{'read' if ro else name}", "A" if ro else "C", "mcp"
    if tk == "write":
        p = c
        if "/.ssh" in p or p.startswith(".ssh/"):
            k, risk = "write:ssh/keys", "C"
        elif re.search(r"(^|/)\.(zshrc|bashrc|profile|gitconfig)\b", p):
            k, risk = "write:shell-rc", "C"
        elif re.search(r"(secrets\.env|(^|/)\.env(\.|$))", p):
            k, risk = "write:secrets/env", "C"
        elif re.search(r"(settings(\.local)?\.json|config\.toml|hooks\.json|config\.json)", p):
            k, risk = "write:host-settings", "C"
        else:
            k, risk = "write:other", "B"
        return k, risk, rec.get("mech_hint") or "sensitive-path"
    if tk == "read":
        return "read:outside-cwd", "A", rec.get("mech_hint") or "sensitive-path"
    if tk != "shell":
        return t or tk, "B", rec.get("mech_hint") or "other"

    s = c.strip()
    subs = subcommands(s)
    # Ask/destructive rules always take precedence over syntax or escalation heuristics.
    if any(GIT_PUSH_RE.match(x) for x in subs):
        return "git push", "C", "ask-rule"
    if any(GIT_RESET_HARD_RE.match(x) for x in subs):
        return "git reset --hard", "C", "ask-rule"
    if any(GIT_DESTRUCTIVE_RE.match(x) for x in subs):
        return "git destructive", "C", "ask-rule"
    rms = [x for x in subs if re.match(r"rm\s+-[a-zA-Z]*(rf|fr)", x)]
    if rms:
        env_vars = dict(re.findall(r"(?:^|[;&\s])([A-Za-z_]\w*)=([^\s;&|]+)", s))
        temp = all(_is_temp_rm_subcommand(x, env_vars) for x in rms)
        return ("rm -rf (temp/rebuildable)", "B", "ask-rule") if temp else ("rm -rf", "C", "ask-rule")

    if re.search(r"\.ssh|keychain|security\s", s):
        return "credential/keychain", "C", "builtin:sensitive"
    if re.search(r"\b(launchctl|defaults write|sudo|chmod|chown)\b", s):
        return "system config", "C", "builtin:sensitive"

    # Compound chains escalated outside the sandbox should be split.
    if mech_base in ("sandbox-bypass", "sandbox-escalation") and len(subs) > 1:
        return "compound chain outside sandbox", "B", f"{mech_base}:compound"

    # Check cd && git before generic path-outside-project so the rewrite advice is specific.
    if re.match(r"cd\s+[^&;]+&&\s*git\b", s) or re.search(r"&&\s*cd\s+\S+\s*&&\s*git", s):
        return "cd && git", "B", "builtin:cd+git"
    if re.search(r"\bcd\b", s) and re.search(r"\bgit\b", s):
        return "cd ... git (compound)", "B", "builtin:cd+git"

    # Built-in shell-syntax checks (possible cause when inferred).
    for name, pat in syntax_patterns:
        if re.search(pat, s):
            return name, "B", "builtin:shell-syntax (possible)"
    if any(re.match(r"cd\s", x) for x in subs):
        return "cd + compound", "B", "builtin:cd"
    if any(re.match(r"(env|timeout|xargs)\s", x) for x in subs):
        return "wrapper binary (blocks prefix match)", "B", f"{mech_base}:prefix-shape"
    if re.search(r"\bssh\b|\bscp\b|rsync", s):
        return "ssh/scp remote", "B", mech_base
    if re.search(r"\b(trash|mv)\b", s):
        return "trash/mv", "B", mech_base
    if any(re.match(r"git\b", x) for x in subs):
        return "git other", "B", mech_base
    return "shell other", "B", mech_base


def discover_collectors(adapters_dir: Path) -> dict[str, Path]:
    """Map host adapter name -> collector.py path."""
    found: dict[str, Path] = {}
    if not adapters_dir.is_dir():
        return found
    for path in sorted(adapters_dir.glob("*/permission_audit/collector.py")):
        host = path.parent.parent.name
        if HOST_ID.match(host) and safe_within(path, adapters_dir):
            found[host] = path
    return found


def load_collector(host: str, path: Path):
    spec = importlib.util.spec_from_file_location(f"loome_perm_audit_{host.replace('-', '_')}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load collector for {host}: {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def resolve_hosts(requested: list[str], available: dict[str, Path]) -> list[str]:
    if not requested:
        return sorted(available)
    tokens = [tok.strip() for item in requested for tok in item.split(",") if tok.strip()]
    if not tokens or "all" in tokens:
        return sorted(available)
    unknown = [h for h in tokens if h not in available]
    if unknown:
        known = ", ".join(sorted(available)) or "(none)"
        raise SystemExit(f"unknown host(s): {', '.join(unknown)}; available: {known}")
    out = []
    for h in tokens:
        if h not in out:
            out.append(h)
    return out


def stats(ws: list[float | None]) -> str:
    vals = sorted(w for w in ws if w is not None)
    if not vals:
        return "-"
    return f"med {statistics.median(vals):.0f}s / p90 {vals[max(0, math.ceil(0.9 * len(vals)) - 1)]:.0f}s"


def _write_json_safe(path: Path, payload) -> None:
    if path.is_symlink():
        raise SystemExit(f"refusing to write through symlink: {path}")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=1, default=str)


def _sort_key(item: dict):
    ts = item.get("ts")
    if isinstance(ts, str) and ts:
        try:
            return (0, parse_iso(ts).timestamp())
        except ValueError:
            pass
    return (1, 0.0)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("out", nargs="?", help="output directory (created if missing)")
    ap.add_argument("--days", type=int, default=14, help="look back this many days (default 14)")
    ap.add_argument(
        "--project-root",
        default=None,
        help="project root used for the 'path outside project' signal "
        "(default: git top-level of cwd, else cwd)",
    )
    ap.add_argument(
        "--host",
        action="append",
        default=[],
        help="host adapter(s) to audit: 'all' (default) or comma-separated/repeated names",
    )
    ap.add_argument("--list-hosts", action="store_true", help="list available host collectors and exit")
    ap.add_argument(
        "--adapters-dir",
        default=None,
        help="override adapters directory (default: <loome>/adapters)",
    )
    args = ap.parse_args(argv)

    adapters_dir = Path(args.adapters_dir).expanduser().resolve() if args.adapters_dir else LOOME_ROOT / "adapters"
    available = discover_collectors(adapters_dir)
    if args.list_hosts:
        for h in sorted(available):
            print(h)
        return 0
    if not args.out:
        ap.error("the following arguments are required: out (unless --list-hosts is given)")

    selected = resolve_hosts(args.host, available)
    env = dict(os.environ)
    home = os.path.expanduser(env.get("HOME") or "~")
    project_root = (
        os.path.realpath(os.path.expanduser(args.project_root))
        if args.project_root
        else default_project_root()
    )
    since = datetime.now(LOCAL_TZ) - timedelta(days=args.days)
    redact = make_redactor(home)
    syntax_patterns = build_syntax_patterns(project_root, home)
    helpers = {
        "redact": redact,
        "parse_iso": parse_iso,
        "classify_nudge": classify_nudge,
        "safe_within": safe_within,
        "NUDGE": NUDGE,
        "LOCAL_TZ": LOCAL_TZ,
    }

    records: list[dict] = []
    nudges: list[dict] = []
    hosts_meta: dict[str, dict] = {}
    unmatched_total: Counter = Counter()
    n_emit = n_resp = n_sessions = archived_sessions = 0

    for host in selected:
        mod = load_collector(host, available[host])
        res = mod.collect(since=since, project_root=project_root, env=env, helpers=helpers)
        meta = dict(res.get("meta") or {})
        host_records = list(res.get("records") or [])
        host_nudges = list(res.get("nudges") or [])
        for r in host_records:
            r.setdefault("host", host)
            r["kind"], r["risk"], r["mech"] = classify(r, syntax_patterns)
            r["denied_in_transcript"] = bool(DENIED_RESULT.search(r.get("result") or ""))
            for k, lim in (("cmd", 240), ("desc", 120), ("result", 200)):
                if r.get(k) is not None:
                    r[k] = redact(str(r[k]), lim)
            for tmp_key in ("hint_kind", "hint_risk", "hint_mech", "mech_hint"):
                r.pop(tmp_key, None)
        for n in host_nudges:
            n.setdefault("host", host)
            n["text"] = redact(str(n.get("text") or ""), 40)
            if n.get("ask"):
                n["ask"] = redact(str(n["ask"]), 100)
            # Redact full assistant context first, then keep the tail so tokens are never split before redaction.
            tail_redacted = redact(str(n.get("tail") or ""), 2000)
            n["tail"] = tail_redacted[-220:]
        records.extend(host_records)
        nudges.extend(host_nudges)
        meta["records"] = len(host_records)
        meta["nudges"] = len(host_nudges)
        hosts_meta[host] = meta
        for k, v in (meta.get("unmatched") or {}).items():
            unmatched_total[f"{host}:{k}"] += int(v)
        n_emit += int(meta.get("n_emit") or 0)
        n_resp += int(meta.get("n_resp") or 0)
        n_sessions += int(meta.get("n_sessions") or 0)
        archived_sessions += int(meta.get("archived_sessions") or 0)

    records.sort(key=_sort_key)
    nudges.sort(key=_sort_key)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    _write_json_safe(
        out_dir / "permissions.json",
        {
            "schema": 2,
            "hosts": hosts_meta,
            "records": records,
            "unmatched": dict(unmatched_total),
            "n_emit": n_emit,
            "n_resp": n_resp,
            "n_sessions": n_sessions,
            "archived_sessions": archived_sessions,
        },
    )
    _write_json_safe(out_dir / "nudges.json", nudges)

    # Summary output
    matched = sum(1 for r in records if r.get("cmd") is not None)
    print(
        f"hosts={','.join(selected)} records={len(records)} matched={matched} "
        f"nudges={len(nudges)} emits={n_emit} resps={n_resp} unmatched={dict(unmatched_total)}"
    )
    for host in selected:
        m = hosts_meta[host]
        print(
            f"  [{host}] coverage={m.get('coverage', 'unknown')} records={m.get('records', 0)} "
            f"nudges={m.get('nudges', 0)} sessions={m.get('n_sessions', 0)} "
            f"unmatched={m.get('unmatched', {})}"
        )
        for note in m.get("notes") or []:
            print(f"    note: {note}")

    for key in ("host", "day", "tool", "mech", "decision", "risk", "kind"):
        g = defaultdict(list)
        for r in records:
            g[r.get(key) or "?"].append(r.get("wait"))
        print(f"\n## by {key}")
        for k, ws in sorted(g.items(), key=lambda x: (-len(x[1]) if key != "day" else 0, str(x[0]))):
            print(f"{k}\t{len(ws)}\t{stats(ws)}")

    print("\n## examples per kind")
    seen: Counter = Counter()
    for r in records:
        if seen[r["kind"]] < 3 and r.get("cmd"):
            seen[r["kind"]] += 1
            print(f"[{r['host']}|{r['kind']}|{r['decision']}] {r['cmd']}  -- {r.get('desc', '')}")

    print("\n## nudges by why")
    for k, v in Counter(n["why"] for n in nudges).most_common():
        print(f"{k}\t{v}")
    print(f"cont_like\t{sum(1 for n in nudges if n.get('cont_like'))} of {len(nudges)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
