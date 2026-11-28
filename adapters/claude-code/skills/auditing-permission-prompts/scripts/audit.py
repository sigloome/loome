#!/usr/bin/env python3
"""Read-only audit of Claude desktop permission prompts and "continue" nudges.

Joins desktop log events (main*.log) to CLI transcripts through
~/Library/Application Support/Claude/claude-code-sessions/**/local_*.json
(sessionId -> cliSessionId). Writes JSON results to the given output dir.
Never writes outside the output dir; never prints secrets (commands are redacted).
"""
import argparse, glob, json, math, os, re, subprocess, sys, statistics
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta

HOME = os.path.expanduser("~")
LOGS = sorted(glob.glob(f"{HOME}/Library/Logs/Claude/main*.log"))
META = glob.glob(f"{HOME}/Library/Application Support/Claude/claude-code-sessions/**/local_*.json", recursive=True)
PROJ = f"{HOME}/.claude/projects"
LOCAL_TZ = datetime.now().astimezone().tzinfo


def default_project_root():
    """Git top-level of the current directory, else the current directory."""
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=10)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return os.getcwd()


ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
ap.add_argument("out", help="output directory (created if missing)")
ap.add_argument("--days", type=int, default=14, help="look back this many days (default 14)")
ap.add_argument("--project-root", default=None,
                help="project root used for the 'path outside project' signal "
                     "(default: git top-level of the current directory, else the current directory)")
ARGS = ap.parse_args()
OUT = ARGS.out
PROJECT_ROOT = os.path.realpath(os.path.expanduser(ARGS.project_root)) if ARGS.project_root else default_project_root()
SINCE = datetime.now(LOCAL_TZ) - timedelta(days=ARGS.days)

TS = r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)"
RE_EMIT = re.compile(TS + r".*Emitted tool permission request (\S+) for (\S+) in session (local_\S+)")
RE_RESP = re.compile(TS + r".*respondToToolPermission: requestId=([^,]+), decision=([a-zA-Z_]+)")
RE_MODE = re.compile(TS + r".*\[permissionMode\] spawn (local_\S+) mode=(\S+)(?:.*effective=(\S+))?")

SECRET = re.compile(r"(?i)(token|secret|password|passwd|cookie|authorization|api[_-]?key|bearer)([\s=:\"']+)[^\s\"']+")
LONGHEX = re.compile(r"\b[A-Za-z0-9_\-]{32,}\b")


def redact(s, n=160):
    s = SECRET.sub(r"\1\2<redacted>", s or "")
    s = LONGHEX.sub("<id>", s)
    s = s.replace(HOME, "~")
    s = re.sub(r"[\w.+-]+@[\w-]+\.[\w.]+", "<email>", s)
    s = re.sub(r"\b1[3-9]\d{9}\b", "<phone>", s)
    return s.replace("\n", " ⏎ ")[:n]


def parse_local(ts):
    return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=LOCAL_TZ)


def parse_iso(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


# 1. Log events
emits, resps, modes = {}, {}, {}
for f in LOGS:
    for line in open(f, errors="replace"):
        if "permission" not in line.lower():
            continue
        m = RE_EMIT.search(line)
        if m:
            emits[m[2]] = dict(ts=parse_local(m[1]), tool=m[3], local=m[4])
            continue
        m = RE_RESP.search(line)
        if m:
            resps[m[2]] = dict(ts=parse_local(m[1]), decision=m[3])
            continue
        m = RE_MODE.search(line)
        if m:
            modes[m[2]] = (m[3], m[4])

# 2. Session metadata
meta = {}
for f in META:
    try:
        d = json.load(open(f))
    except Exception:
        continue
    ids = {d.get("cliSessionId"), d.get("lastAssistantCliSessionId")} - {None}
    meta[d["sessionId"]] = dict(cli=ids, archived=d.get("isArchived"), mode=d.get("permissionMode"),
                                title=d.get("title"), cwd=d.get("cwd"))

# 3. Transcript index (top-level only; subagent prompts surface via parent session)
paths = {}
for p in glob.glob(f"{PROJ}/*/*.jsonl"):
    paths[os.path.basename(p)[:-6]] = p


def load_session(cli, with_sub=False):
    """Return list of (ts, kind, payload) for tool_use / tool_result / user text / assistant text.
    with_sub also reads <cli>/subagents/*.jsonl, since subagent prompts surface in the parent session."""
    p = paths.get(cli)
    if not p:
        return None
    files = [p] + (glob.glob(p[:-6] + "/subagents/*.jsonl") if with_sub else [])
    ev = []
    for line in (l for f in files for l in open(f, errors="replace")):
        try:
            o = json.loads(line)
        except Exception:
            continue
        t = o.get("timestamp")
        if not t:
            continue
        ts = parse_iso(t)
        msg = o.get("message") or {}
        c = msg.get("content")
        typ = o.get("type")
        if isinstance(c, str):
            ev.append((ts, f"{typ}_text", c, o))
            continue
        for b in c or []:
            if not isinstance(b, dict):
                continue
            bt = b.get("type")
            if bt == "tool_use":
                ev.append((ts, "tool_use", b, o))
            elif bt == "tool_result":
                rc = b.get("content")
                if isinstance(rc, list):
                    rc = " ".join(x.get("text", "") for x in rc if isinstance(x, dict))
                ev.append((ts, "tool_result", dict(id=b.get("tool_use_id"), text=str(rc)[:600],
                                                   err=b.get("is_error")), o))
            elif bt == "text":
                ev.append((ts, f"{typ}_text", b.get("text", ""), o))
    return ev


def name_match(tu, logged):
    """Log names look like Bash, mcp__x__y, computer:request_access, browser:open_site."""
    if tu == logged:
        return True
    if ":" in logged:
        fam, act = logged.split(":", 1)
        if fam == "computer": return tu.startswith("mcp__computer-use__") and (act in tu or act == "request_access")
        if fam == "browser": return "claude-in-chrome" in tu or "Claude_Browser" in tu
    return tu.split("__")[-1] == logged.split("__")[-1]


cache = {}
records, unmatched = [], Counter()
for rid, e in sorted(emits.items(), key=lambda x: x[1]["ts"]):
    if e["ts"] < SINCE:
        continue
    r = resps.get(rid)
    rec = dict(rid=rid, ts=e["ts"].isoformat(), day=e["ts"].strftime("%m-%d"), tool=e["tool"],
               decision=r["decision"] if r else "none",
               wait=(r["ts"] - e["ts"]).total_seconds() if r else None,
               archived=meta.get(e["local"], {}).get("archived"),
               mode=(modes.get(e["local"]) or (meta.get(e["local"], {}).get("mode"),))[0])
    m = meta.get(e["local"])
    best = None
    if not m:
        unmatched["no_meta"] += 1
    else:
        for cli in m["cli"]:
            if cli not in cache:
                cache[cli] = load_session(cli, with_sub=True)
            ev = cache[cli]
            if not ev:
                continue
            for ts, kind, b, o in ev:
                if kind == "tool_use" and name_match(b.get("name", ""), e["tool"]) \
                        and timedelta(seconds=-120) <= e["ts"] - ts <= timedelta(seconds=3):
                    if best is None or ts > best[0]:
                        best = (ts, b, ev)
        if not best:
            unmatched["no_tool_use" if any(cache.get(c) for c in m["cli"]) else "no_transcript"] += 1
    if best:
        b = best[1]
        inp = b.get("input", {})
        rec["cmd"] = inp.get("command") or inp.get("file_path") or inp.get("url") or \
            json.dumps({k: str(v)[:60] for k, v in inp.items()}, ensure_ascii=False)
        rec["desc"] = inp.get("description", "")
        res = next((x[2] for x in best[2] if x[1] == "tool_result" and x[2]["id"] == b.get("id")), None)
        rec["result"] = res["text"][:300] if res else ""
    records.append(rec)


def subcommands(s):
    """Rough split into simple commands, dropping leading VAR=value assignments."""
    out = []
    for part in re.split(r"&&|\|\||[;|\n]", s):
        part = re.sub(r"^\s*(\w+=\S*\s+)*", "", part).strip()
        if part:
            out.append(part)
    return out


def project_root_forms(root):
    """Spellings of the project root as it can appear in a command (absolute, ~/..., $HOME/...)."""
    forms = [root]
    if root == HOME or root.startswith(HOME + "/"):
        rel = root[len(HOME):]
        forms += ["~" + rel, "$HOME" + rel]
    return "|".join(re.escape(x) for x in forms)


# Most specific first; each maps to the rewrite listed in references/rubric.md.
# The "outside project" pattern skips any path token that mentions the project root.
SYNTAX = [
    ("heredoc / inline script", r"<<-?\s*['\"]?\w+|\bpython3?\s+(-I\s+)?-(\s|$)|\bnode\s+-e\b"),
    ("cd to variable path", r"\bcd\s+\"?\$"),
    ("brace/quote expansion", r"\$\{[^}]*['\"]|\{\s[^}]*;\s*\}"),
    ("command substitution", r"\$\(|`|\beval\b"),
    ("multi-line command", r"\n"),
    ("shell loop", r"\b(for|while)\b[^\n]*;\s*do\b"),
    ("path outside project", r"(^|[\s='\"])(?!\S*(?:" + project_root_forms(PROJECT_ROOT) + r"))(~/|\$HOME\b|/Users/)"),
]


def syntax_signal(s, subs):
    for name, pat in SYNTAX:
        if re.search(pat, s):
            return name
    return None


def classify(rec):
    t, c = rec["tool"], (rec.get("cmd") or "")
    if t == "AskUserQuestion": return "AskUserQuestion", "C", "decision"
    if t == "ExitPlanMode": return "ExitPlanMode", "C", "decision"
    if t.startswith("computer:"): return "computer-use request_access", "C", "builtin:computer-use grant"
    if t.startswith("browser:"): return f"chrome {t.split(':')[1]} (site grant)", "B", "builtin:chrome site grant"
    if t == "Workflow": return "Workflow launch", "C", "builtin:workflow"
    if t.startswith("mcp__"):
        srv, name = t.split("__")[1], t.split("__")[-1]
        ro = re.match(r"(get|list|read|query|search|find|tabs_context|screenshot|health|whoami|help|guide|discover)", name)
        if "mobile" in srv or "ios" in srv:
            return f"mcp:{srv}:{'remote-device' if 'remote' in name else name}", "C" if "remote" in name else "B", "mcp"
        return f"mcp:{srv}:{'read' if ro else name}", "A" if ro else "C", "mcp"
    if t in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        p = c
        k = "write:.claude/settings" if "/.claude/settings" in p else "write:~/.claude" if "/.claude/" in p \
            else "write:ssh/keys" if "/.ssh" in p else "write:shell-rc" if re.search(r"/\.(zshrc|bashrc|profile|gitconfig)", p) \
            else "write:other"
        return k, "B", "sensitive-path"
    if t == "Read": return "read:outside-cwd", "A", "sensitive-path"
    if t != "Bash": return f"{t}", "B", "other"
    s = c.strip()
    subs = subcommands(s)
    # Ask rules match per subcommand, so only a subcommand that starts with the pattern counts.
    if any(re.match(r"git\s+push\b", x) for x in subs): return "git push", "C", "ask-rule"
    if any(re.match(r"git\s+reset\s+--hard\b", x) for x in subs): return "git reset --hard", "C", "ask-rule"
    rms = [x for x in subs if re.match(r"rm\s+-[a-zA-Z]*(rf|fr)", x)]
    if rms:
        # Resolve simple VAR=path assignments so `rm -rf $S/x` with S=<scratchpad> counts as temp.
        env = dict(re.findall(r"(?:^|[;&\s])([A-Za-z_]\w*)=([^\s;&|]+)", s))
        for _ in range(2):
            rms = [re.sub(r"\$\{?(\w+)\}?", lambda m: env.get(m.group(1), m.group(0)), x) for x in rms]
        # Temp or rebuildable targets only need different wording (trash / rm -r); everything else keeps asking.
        temp = all(re.search(r"(/tmp/|/private/tmp/|scratchpad|/T/|node_modules|/dist\b|/build\b|__pycache__|\.cache)", x) for x in rms)
        return ("rm -rf (temp/rebuildable)", "B", "ask-rule") if temp else ("rm -rf", "C", "ask-rule")
    # Built-in shell-syntax checks fire even in bypass mode; the fix is how the command is written.
    syn = syntax_signal(s, subs)
    # Possible cause only: each signal alone did not prompt in a 2026-11-28 bypass-mode test.
    if syn: return syn, "B", "builtin:shell-syntax (possible)"
    if re.match(r"cd\s+[^&;]+&&\s*git\b", s) or re.search(r"&&\s*cd\s+\S+\s*&&\s*git", s): return "cd && git", "B", "builtin:cd+git"
    if re.search(r"\bcd\b", s) and re.search(r"\bgit\b", s): return "cd ... git (compound)", "B", "builtin:cd+git"
    if any(re.match(r"cd\s", x) for x in subs): return "cd + compound", "B", "builtin:cd"
    if any(re.match(r"(\S*/)?dws\b", x) for x in subs): return "dws (DingTalk CLI)", "C" if re.search(r"send|create|update|post|\+send", s) else "A", "builtin/other"
    if re.search(r"\bssh\b|\bscp\b|rsync", s): return "ssh/scp remote", "B", "builtin/other"
    if re.search(r"\.ssh|keychain|security\s", s): return "credential/keychain", "C", "builtin:sensitive"
    if re.search(r"\b(launchctl|defaults write|sudo|chmod|chown)\b", s): return "system config", "C", "builtin:sensitive"
    if re.search(r"\$\(|`|eval\b", s): return "command substitution", "B", "builtin:injection-check"
    if re.search(r"\b(trash|mv)\b", s): return "trash/mv", "A", "builtin/other"
    if any(re.match(r"git\b", x) for x in subs): return "git other", "B", "builtin/other"
    return "bash other", "B", "builtin/other"


for r in records:
    r["kind"], r["risk"], r["mech"] = classify(r)
    r["denied_in_transcript"] = bool(re.search(r"doesn't want to proceed|was rejected|Permission to use", r.get("result", "")))
    # Persist only redacted text; raw commands may contain secrets.
    for k, n in (("cmd", 240), ("desc", 120), ("result", 200)):
        if r.get(k) is not None:
            r[k] = redact(r[k], n)

# 4. Continue nudges
NUDGE = re.compile(r"^\s*(继续|继续吧|接着|接着做|接着来|然后呢|好的?[，,]?\s*继续|嗯[，,]?继续|你停了|怎么停了|go on|continue|keep going|carry on|proceed|ok,? continue|好|好的|可以|行|是的?|对|yes|y|ok|okay|嗯|go|do it|做吧|开始吧|开始|执行吧|改吧|提交吧|可以的|没问题|1|ok 继续)[。.!！~]*\s*$", re.I)
ASKS = re.compile(r"(要我继续|是否继续|要不要我|需要我.{0,12}吗|我可以.{0,20}吗|shall I|should I|want me to|would you like me|do you want me|let me know if|确认后|等你确认|你确认|请确认)", re.I)
nudges, seen_uuid = [], set()
USER_ACT = re.compile(r"(告诉我|告诉我一声|好了之后|之后告诉|tell me|let me know when|reply|登录|解锁|扫码|输入.{0,10}验证码|点.{0,6}(确定|允许)|unlock|log in|sign in)", re.I)
for cli, p in paths.items():
    if os.path.getmtime(p) < (datetime.now().timestamp() - (ARGS.days + 3) * 86400):
        continue
    ev = load_session(cli)
    if not ev:
        continue
    last_asst, last_tool, last_wrap, prev_ts = "", None, None, None
    for ts, kind, b, o in ev:
        if kind == "assistant_text":
            last_asst = b
        elif kind == "tool_use":
            last_tool = b.get("name")
            if b.get("name", "").endswith("wrap_up"):
                last_wrap = b.get("input", {})
        elif kind == "tool_result":
            last_tool_res = b
        elif kind == "user_text" and not o.get("isMeta") and not str(b).startswith("<"):
            txt = str(b).strip()
            if ts < SINCE or o.get("uuid") in seen_uuid:  # forked/resumed sessions copy history
                last_asst, last_wrap = "", None
                continue
            seen_uuid.add(o.get("uuid"))
            if NUDGE.match(txt) or (len(txt) <= 6 and "继续" in txt):
                cont_like = bool(re.search(r"继续|接着|continue|go on|keep going|停了|然后呢", txt, re.I))
                if re.search(r"limit|quota|rate.?limit|usage limit|额度", last_asst, re.I): why = "quota/limit"
                elif re.search(r"(error|failed|失败|报错|API Error)", last_asst[-300:], re.I): why = "error"
                elif re.search(r"(后台|background|等待.*完成|will notify|运行中|still running|回来后|结果回来|subagent|子 ?Agent)", last_asst[-400:], re.I): why = "background task"
                elif USER_ACT.search(last_asst[-400:]) or USER_ACT.search(str((last_wrap or {}).get("ask") or "")): why = "waited for user physical step"
                elif re.search(r"compact|summary of the conversation|上下文", last_asst[-300:], re.I): why = "compaction"
                elif last_wrap and last_wrap.get("ask"): why = "wrap_up ask (go-ahead)"
                elif ASKS.search(last_asst[-400:]): why = "asked to proceed in text"
                elif last_tool in ("AskUserQuestion", "ExitPlanMode"): why = "decision tool"
                elif cont_like: why = "stopped mid-task (no ask)"
                else: why = "short reply to question"
                nudges.append(dict(ts=ts.isoformat(), day=ts.astimezone(LOCAL_TZ).strftime("%m-%d"), cli=cli,
                                   text=txt[:20], why=why, cont_like=cont_like,
                                   ask=redact((last_wrap or {}).get("ask") or "", 100) if why.startswith("wrap") else "",
                                   tail=redact(last_asst[-220:], 220)))
            last_asst, last_wrap = "", None

os.makedirs(OUT, exist_ok=True)
json.dump(dict(records=records, unmatched=unmatched, n_emit=len(emits), n_resp=len(resps),
               n_meta=len(meta), archived_meta=sum(1 for m in meta.values() if m["archived"])),
          open(f"{OUT}/permissions.json", "w"), ensure_ascii=False, indent=1, default=str)
json.dump(nudges, open(f"{OUT}/nudges.json", "w"), ensure_ascii=False, indent=1)

# 5. Summary print
def stats(ws):
    ws = sorted(w for w in ws if w is not None)
    if not ws:
        return "-"
    return f"med {statistics.median(ws):.0f}s / p90 {ws[max(0, math.ceil(0.9 * len(ws)) - 1)]:.0f}s"


matched = sum(1 for r in records if r.get("cmd") is not None)
print(f"emits={len(emits)} resps={len(resps)} matched={matched} unmatched={dict(unmatched)} meta={len(meta)}")
for key in ("day", "tool", "mech", "decision", "risk", "kind"):
    g = defaultdict(list)
    for r in records: g[r[key]].append(r["wait"])
    print(f"\n## by {key}")
    for k, ws in sorted(g.items(), key=lambda x: (-len(x[1]) if key != "day" else 0, x[0])):
        print(f"{k}\t{len(ws)}\t{stats(ws)}")
print("\n## examples per kind")
seen = Counter()
for r in records:
    if seen[r["kind"]] < 3 and r.get("cmd"):
        seen[r["kind"]] += 1
        print(f"[{r['kind']}|{r['decision']}] {redact(r['cmd'])}  -- {redact(r.get('desc',''),60)}")
print("\n## nudges by why")
for k, v in Counter(n["why"] for n in nudges).most_common(): print(k, v)
print("cont_like", sum(n["cont_like"] for n in nudges), "of", len(nudges))
