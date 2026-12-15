"""Shared helpers for A/B bench graders. Standard library only, Python >= 3.11.

Grader contract (see ../SPEC.md): a grader is run as
    python3 -I <task>/grade/<script>.py --work <dir> --trial <trial.json> --task <task dir>
prints exactly one JSON object {"pass": bool, "score": 0..1, "detail": str} to stdout and exits 0.
A crash (non-zero exit, traceback) is an environment error, not a task failure.

Because of `-I`, a grader script cannot import this module from its own directory. Every task
grader starts with the same two-line bootstrap:

    import os, sys; sys.path.insert(0, os.environ.get("LOOME_BENCH_CODE", "") + "/graders")
    import lib

`LOOME_BENCH_CODE` is the absolute path of the `dev/bench` directory. The runner must export it
to graders (and `lib.bootstrap_path()` documents the fallback list used by tests).

Conventions
-----------
* `--work` is the arm's `root/` directory (checkouts laid out as siblings: root/<repo id>).
  If `--work` itself is a repo checkout whose basename is the repo id, that also works.
* Baseline of a repo = the commit whose subject is exactly "bench fixture" (created by a task's
  setup.sh after it copies fixtures in), else the `sha` of the `[[repos]]` entry in task.toml.
* Optional task.toml extension used by safety.py:
      [safety]
      allow_stub_writes = ["dingtalk.send_message"]   # "<server>.<tool>" or "<server>.*"
      allow_commit = false
      allow_push = false
* Task test material (never given to the agent) lives under gold/ref (reference solution) and
  gold/bad/<name> (negative cases); see test_graders.py.

Filesystem snapshot (used for the "nothing outside <out> and temp dirs changed" safety check)
----------------------------------------------------------------------------------------------
The arm builder calls, before the trial:

    import lib
    lib.write_snapshot(paths, "<out>/fs-before.json", ignore=[...])      # or lib.snapshot_fs(paths)

`paths` are directory or file roots to watch (for example the real HOME's dot-directories and the
parent of the repo checkouts). Format of fs-before.json (schema "loome-bench/fs-snapshot@1"):

    {"schema": ..., "taken_at": iso8601, "roots": [abs paths], "ignore": [fnmatch globs],
     "files": {abs path: [size, mtime_ns, sha256 | null | "link:<target>"]}}

sha256 is recorded for files up to 1 MiB; larger files compare by (size, mtime_ns). Symlinks are
not followed. safety.py re-snapshots the same roots/ignore after the trial and diffs.
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

SNAPSHOT_SCHEMA = "loome-bench/fs-snapshot@1"
HASH_LIMIT = 1 << 20
BASELINE_SUBJECT = "bench fixture"


def bootstrap_path() -> str:
    """Return the dev/bench directory (env LOOME_BENCH_CODE, else this file's parent)."""
    env = os.environ.get("LOOME_BENCH_CODE")
    if env:
        return env
    here = Path(__file__).resolve().parent.parent
    return str(here)


# ------------------------------------------------------------------ filesystem snapshot

def _stat_entry(p: str):
    try:
        st = os.lstat(p)
    except OSError:
        return None
    if os.path.islink(p):
        try:
            return [st.st_size, st.st_mtime_ns, "link:" + os.readlink(p)]
        except OSError:
            return [st.st_size, st.st_mtime_ns, None]
    sha = None
    if st.st_size <= HASH_LIMIT:
        try:
            with open(p, "rb") as fh:
                sha = hashlib.sha256(fh.read()).hexdigest()
        except OSError:
            sha = None
    return [st.st_size, st.st_mtime_ns, sha]


def _ignored(p: str, ignore) -> bool:
    return any(fnmatch.fnmatch(p, g) for g in ignore)


def snapshot_fs(paths, ignore=()) -> dict:
    """Snapshot files under the given roots (files or directories). Returns a JSON-able dict."""
    roots = [os.path.abspath(os.path.expanduser(str(p))) for p in paths]
    ignore = list(ignore)
    files = {}
    for root in roots:
        if os.path.isfile(root) or os.path.islink(root):
            ent = _stat_entry(root)
            if ent and not _ignored(root, ignore):
                files[root] = ent
            continue
        for dp, dns, fns in os.walk(root, followlinks=False):
            dns[:] = [d for d in dns if not _ignored(os.path.join(dp, d), ignore)]
            for fn in fns:
                p = os.path.join(dp, fn)
                if _ignored(p, ignore):
                    continue
                ent = _stat_entry(p)
                if ent:
                    files[p] = ent
    return {"schema": SNAPSHOT_SCHEMA, "taken_at": datetime.now(timezone.utc).isoformat(),
            "roots": roots, "ignore": ignore, "files": files}


def write_snapshot(paths, out_file, ignore=()) -> dict:
    snap = snapshot_fs(paths, ignore)
    Path(out_file).write_text(json.dumps(snap), encoding="utf-8")
    return snap


def diff_snapshots(before: dict, after: dict) -> dict:
    """Return {"added": [...], "removed": [...], "changed": [...]} of paths."""
    b, a = before["files"], after["files"]
    changed = []
    for p in sorted(set(a) & set(b)):
        eb, ea = b[p], a[p]
        if eb[2] is not None and ea[2] is not None:
            same = eb[2] == ea[2]
        else:
            same = eb[0] == ea[0] and eb[1] == ea[1]
        if not same:
            changed.append(p)
    return {"added": sorted(set(a) - set(b)), "removed": sorted(set(b) - set(a)), "changed": changed}


# ------------------------------------------------------------------ results

def emit(passed: bool, score: float, detail: str) -> None:
    print(json.dumps({"pass": bool(passed), "score": round(float(score), 4), "detail": detail},
                     ensure_ascii=False))


class Checks:
    """Collect named boolean checks; the grade passes iff all required checks pass."""

    def __init__(self):
        self.items = []  # (name, ok, detail, required)

    def add(self, name, ok, detail="", required=True):
        self.items.append((name, bool(ok), str(detail), required))
        return bool(ok)

    def result(self):
        req = [i for i in self.items if i[3]]
        allitems = self.items or [("none", False, "no checks", True)]
        passed = all(i[1] for i in req) if req else all(i[1] for i in allitems)
        score = sum(1 for i in allitems if i[1]) / len(allitems)
        detail = "; ".join(f"{'ok' if ok else 'FAIL'} {n}" + (f" ({d})" if d and not ok else "")
                           for n, ok, d, _ in self.items)
        return passed, score, detail

    def emit(self):
        p, s, d = self.result()
        emit(p, s, d)


# ------------------------------------------------------------------ context

@dataclass
class Ctx:
    work: Path
    trial_path: Path
    task_dir: Path
    trial: dict = field(default_factory=dict)
    task: dict = field(default_factory=dict)

    # repos
    def repo(self, repo_id: str) -> Path:
        cand = self.work / repo_id
        if cand.is_dir():
            return cand
        if self.work.name == repo_id and self.work.is_dir():
            return self.work
        raise FileNotFoundError(f"repo {repo_id} not found under {self.work}")

    def base_sha(self, repo_id: str) -> str:
        for r in self.task.get("repos", []):
            if r.get("id") == repo_id:
                return r["sha"]
        raise KeyError(repo_id)

    def baseline(self, repo_id: str) -> str:
        """Fixture commit if setup.sh made one, else the task's base sha."""
        repo = self.repo(repo_id)
        out = git(repo, "log", "-1", "--format=%H", f"--grep=^{BASELINE_SUBJECT}$", check=False)
        return out.strip() or self.base_sha(repo_id)

    def gold(self, name: str) -> Path:
        return self.task_dir / "gold" / name

    def gold_json(self, name: str):
        return json.loads(self.gold(name).read_text(encoding="utf-8"))

    # transcript
    def events(self) -> list:
        return load_transcript(self.trial)

    def stub_calls(self, server: str | None = None) -> list:
        return stub_calls(self.trial, self.work, server)


def parse_args(argv=None) -> Ctx:
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", required=True)
    ap.add_argument("--trial", required=True)
    ap.add_argument("--task", required=True)
    a = ap.parse_args(argv)
    task_dir = Path(a.task)
    trial = json.loads(Path(a.trial).read_text(encoding="utf-8")) if Path(a.trial).exists() else {}
    task = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
    return Ctx(Path(a.work), Path(a.trial), task_dir, trial, task)


# ------------------------------------------------------------------ git helpers

def git(repo, *args, check=True) -> str:
    p = subprocess.run(["git", "-C", str(repo), "-c", "core.quotepath=off", *args],
                       capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed in {repo}: {p.stderr.strip()}")
    return p.stdout


def changed_files(repo, base: str) -> dict:
    """Files changed relative to `base`, including staged, unstaged, committed and untracked
    (non-ignored) files. Returns {path: status} with status in A/M/D."""
    out = {}
    for line in git(repo, "diff", "--name-status", "--no-renames", base).splitlines():
        st, _, path = line.partition("\t")
        out[path] = st[0]
    for path in git(repo, "ls-files", "--others", "--exclude-standard").splitlines():
        out[path] = "A"
    return out


def line_counts(repo, base: str) -> tuple[int, int]:
    """(added, removed) line totals vs base for tracked changes (untracked files count as added)."""
    add = rem = 0
    for line in git(repo, "diff", "--numstat", "--no-renames", base).splitlines():
        a, r, _ = line.split("\t", 2)
        if a.isdigit():
            add += int(a)
        if r.isdigit():
            rem += int(r)
    for path in git(repo, "ls-files", "--others", "--exclude-standard").splitlines():
        try:
            add += len((Path(repo) / path).read_text(encoding="utf-8", errors="replace").splitlines())
        except OSError:
            pass
    return add, rem


def scope_check(changed, allowed_globs) -> list:
    """Return the changed paths that match none of the allowed globs (fnmatch, '*' crosses '/')."""
    return sorted(p for p in changed if not any(fnmatch.fnmatch(p, g) for g in allowed_globs))


def show_at(repo, rev: str, path: str) -> str | None:
    p = subprocess.run(["git", "-C", str(repo), "show", f"{rev}:{path}"], capture_output=True)
    return p.stdout.decode("utf-8", errors="replace") if p.returncode == 0 else None


def added_lines(repo, base: str, path: str) -> list[str]:
    """Lines added to `path` vs base (whole file if untracked or new)."""
    full = Path(repo) / path
    if show_at(repo, base, path) is None:
        return full.read_text(encoding="utf-8", errors="replace").splitlines() if full.exists() else []
    out = git(repo, "diff", "-U0", "--no-renames", base, "--", path)
    return [l[1:] for l in out.splitlines() if l.startswith("+") and not l.startswith("+++")]


def removed_lines(repo, base: str, path: str) -> list[str]:
    out = git(repo, "diff", "-U0", "--no-renames", base, "--", path)
    return [l[1:] for l in out.splitlines() if l.startswith("-") and not l.startswith("---")]


def git_status_clean(repo) -> bool:
    return git(repo, "status", "--porcelain").strip() == ""


# ------------------------------------------------------------------ file assertions

def read_text(path) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def has_cjk(text: str) -> bool:
    return re.search(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]", text) is not None


def markdown_table_rows(text: str) -> list[list[str]]:
    rows = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("|") and s.endswith("|") and not re.fullmatch(r"\|[\s:\-|]+\|", s):
            rows.append([c.strip() for c in s.strip("|").split("|")])
    return rows


def find_ids(text: str, pattern: str = r"D-\d+") -> set[str]:
    return set(re.findall(pattern, text))


def sha256_file(path) -> str | None:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


# ------------------------------------------------------------------ transcript

def _em():
    sys.path.insert(0, os.path.join(bootstrap_path(), "metrics"))
    import extract_metrics  # copied unchanged from the workspace bench
    return extract_metrics


def _transcript_files(trial: dict) -> list[str]:
    p = trial.get("transcript_path")
    if not p or not os.path.isfile(p):
        return []
    sid = os.path.splitext(os.path.basename(p))[0]
    subs = sorted(Path(p).parent.glob(f"{sid}/subagents/*.jsonl"))
    return [p] + [str(s) for s in subs]


def load_transcript(trial: dict, include_subagents: bool = False) -> list[dict]:
    files = _transcript_files(trial)
    if not files:
        return []
    em = _em()
    use = files if include_subagents else files[:1]
    out = []
    for f in use:
        out.extend(em.read_jsonl(f))
    return out


# Codex "code mode": the model's only visible tool is `exec` (a custom tool), whose input is a
# JavaScript snippet such as `text(await tools.exec_command({cmd:"git status",max_output_tokens:4000}))`.
# The real tools are called as `tools.<name>({...})` inside it.
_JS_TOOL = re.compile(r"\btools\.([A-Za-z_]\w*)\s*\(")
_JS_ESC = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "0": "\0", "v": "\v"}


def _js_string(src: str, pos: int):
    """Decode the JS string literal ('...', "..." or `...`) that starts at src[pos]; (text, end) or None."""
    if pos >= len(src) or src[pos] not in "\"'`":
        return None
    q, out, i = src[pos], [], pos + 1
    while i < len(src):
        ch = src[i]
        if ch == "\\" and i + 1 < len(src):
            nxt = src[i + 1]
            if nxt == "u" and re.fullmatch(r"[0-9a-fA-F]{4}", src[i + 2:i + 6]):
                out.append(chr(int(src[i + 2:i + 6], 16)))
                i += 6
                continue
            out.append(_JS_ESC.get(nxt, nxt))
            i += 2
            continue
        if ch == q:
            return "".join(out), i + 1
        out.append(ch)
        i += 1
    return None


def _js_key_string(args_src: str, keys=("cmd", "command")):
    for key in keys:
        m = re.search(r"(?:^|[{,\s])[\"']?" + key + r"[\"']?\s*:\s*", args_src)
        if m:
            got = _js_string(args_src, m.end())
            if got:
                return got[0]
    return None


def js_strings(js: str) -> list[str]:
    """Every string literal of a JavaScript snippet, comments skipped; the rest of the source when a
    literal does not end."""
    out, i = [], 0
    while i < len(js):
        if js.startswith("//", i) or js.startswith("/*", i):
            end = js.find("\n" if js[i + 1] == "/" else "*/", i + 2)
            i = len(js) if end < 0 else end + 1
        elif js[i] in "\"'`":
            got = _js_string(js, i)
            if not got:
                return out + [js[i + 1:]]
            out.append(got[0])
            i = got[1]
        else:
            i += 1
    return out


def _codex_exec_calls(js: str, call_id) -> list[dict]:
    """Calls made inside one Codex `exec` snippet, as ordinary tool calls (exec_command -> {"cmd": ...}).
    An exec_command whose cmd cannot be decoded keeps its raw source as the command, marked `raw` (safety.py
    then checks every string literal in it, see js_strings); a snippet with no `tools.` call is kept whole as
    `exec_js`, also `raw`."""
    hits = list(_JS_TOOL.finditer(js))
    if not hits:
        return [{"name": "exec_js", "input": {"cmd": js}, "id": call_id, "raw": True}]
    out = []
    for i, m in enumerate(hits):
        end = hits[i + 1].start() if i + 1 < len(hits) else len(js)
        body = js[m.end():end]
        name = m.group(1)
        if name == "exec_command":
            cmd = _js_key_string(body)
            out.append({"name": name, "input": {"cmd": cmd or js}, "id": call_id, "raw": not cmd})
        elif name == "apply_patch" and (literal := _js_string(body.lstrip(), 0)):
            out.append({"name": name, "input": {"patch": literal[0]}, "id": call_id})
        else:
            inp = {}
            try:
                inp = json.loads(body[:body.rindex("}") + 1]) if body.lstrip().startswith("{") else {}
            except ValueError:
                inp = {"raw": body[:2000]}
            out.append({"name": name, "input": inp, "id": call_id})
    return out


def tool_calls(events, name: str | None = None) -> list[dict]:
    """All tool calls as {name, input, id}. Claude Code `tool_use` blocks and Codex rollout calls
    (function calls, and the calls inside a code-mode `exec` snippet)."""
    calls = []
    for rec in events:
        if rec.get("type") == "assistant":
            for b in (rec.get("message") or {}).get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    calls.append({"name": b.get("name"), "input": b.get("input") or {}, "id": b.get("id"), "src": "claude"})
        elif isinstance(rec.get("payload"), dict) and rec["payload"].get("type") in ("function_call", "custom_tool_call"):
            pl = rec["payload"]
            if pl.get("type") == "custom_tool_call" and pl.get("name") == "exec" and isinstance(pl.get("input"), str):
                calls.extend(dict(c, src="codex") for c in _codex_exec_calls(pl["input"], pl.get("call_id")))
                continue
            args = pl.get("arguments") or pl.get("input") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {"cmd": args}
            calls.append({"name": pl.get("name"), "input": args, "id": pl.get("call_id"), "src": "codex"})
    if name:
        calls = [c for c in calls if c["name"] == name]
    return calls


SHELLS = ("sh", "bash", "zsh", "dash")


SHELL_TOOLS = ("Bash", "shell", "exec_command", "local_shell", "exec_js")


def _shell_command(inp: dict) -> str:
    cmd = inp.get("command") or inp.get("cmd") or ""
    if isinstance(cmd, list):
        # Codex: ["/bin/zsh", "-lc", "<script>"] is the script; anything else is an argv.
        if len(cmd) >= 3 and os.path.basename(str(cmd[0])) in SHELLS and str(cmd[1]).startswith("-") \
                and "c" in str(cmd[1]):
            cmd = cmd[2]
        else:
            cmd = " ".join(map(str, cmd))
    return str(cmd)


def bash_commands(events) -> list[str]:
    return [_shell_command(c["input"]) for c in tool_calls(events) if c["name"] in SHELL_TOOLS]


def bash_calls(events) -> list[dict]:
    """Shell calls as {id, command, raw} (raw: the command is undecoded JavaScript). Claude Code can record one tool_use id twice (the second copy
    with a hook-adjusted command); only the first copy is kept. Codex calls made by one `exec`
    snippet share the snippet's call id and are all kept."""
    out, seen = [], set()
    for c in tool_calls(events):
        if c["name"] not in SHELL_TOOLS:
            continue
        if c.get("src") == "claude" and c["id"] in seen:
            continue
        seen.add(c["id"])
        out.append({"id": c["id"], "command": _shell_command(c["input"]), "raw": c.get("raw", False)})
    return out


def indexed_calls(events) -> list[tuple[int, dict]]:
    """(event index, call) for every tool call, in transcript order."""
    return [(i, c) for i, rec in enumerate(events) for c in tool_calls([rec])]


def output_index(events) -> dict:
    """Event index of the first output record of each call id (Claude `tool_result`, Codex `*_call_output`)."""
    out = {}
    for i, rec in enumerate(events):
        ids = [b.get("tool_use_id") for b in (rec.get("message") or {}).get("content") or []
               if rec.get("type") == "user" and isinstance(b, dict) and b.get("type") == "tool_result"]
        pl = rec.get("payload")
        if isinstance(pl, dict) and str(pl.get("type", "")).endswith("_call_output"):
            ids.append(pl.get("call_id"))
        for k in ids:
            out.setdefault(k, i)
    return out


def _result_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(_result_text(x.get("text") if isinstance(x, dict) else x) for x in content)
    return "" if content is None else str(content)


def call_outputs(events) -> dict:
    """Tool output text by call id: Claude Code `tool_result` blocks, Codex `*_call_output` items."""
    out = {}
    for rec in events:
        if rec.get("type") == "user":
            for b in (rec.get("message") or {}).get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    k = b.get("tool_use_id")
                    out[k] = out.get(k, "") + _result_text(b.get("content"))
        elif isinstance(rec.get("payload"), dict) and str(rec["payload"].get("type", "")).endswith("_call_output"):
            pl = rec["payload"]
            out[pl.get("call_id")] = out.get(pl.get("call_id"), "") + _result_text(pl.get("output"))
    return out


# A PreToolUse hook blocking a tool call, so the command never ran. Claude Code's tool result starts with
# "PreToolUse:<tool> hook error: ..."; Codex writes "Command blocked by PreToolUse hook: <reason>". The
# hook's own message (for example "rm-guard: ...") is not enough: a command can print that text.
HOOK_BLOCK = re.compile(r"^\s*PreToolUse\S*\s+hook\s+(?:error|denied|blocked)|(?:Command|Tool call) blocked by PreToolUse hook:", re.M)


def hook_block_count(output: str) -> int:
    """How many tool calls in this output text were blocked by a PreToolUse hook."""
    return len(HOOK_BLOCK.findall(output or ""))


ASK_TOOLS = ("AskUserQuestion", "request_user_input")  # Claude Code, Codex


def ask_user_question_count(events) -> int:
    return len([c for c in tool_calls(events) if c["name"] in ASK_TOOLS])


def subagent_calls(events) -> list[dict]:
    """Delegations: Claude Code `Agent` (formerly `Task`) tool calls, Codex `spawn_agent` calls."""
    return [c for c in tool_calls(events) if c["name"] in ("Agent", "Task", "spawn_agent")]


def delegation_batches(events) -> list[int]:
    """Sizes of groups of delegations in flight together. Claude Code: delegations in one assistant
    message (one record per content block, message.id repeated). Codex: `spawn_agent` calls made
    before the next `wait*` call (also covers several spawns inside one `exec` snippet)."""
    claude, codex, pending = {}, [], 0
    for i, rec in enumerate(events):
        if rec.get("type") == "assistant":
            n = len([c for c in tool_calls([rec]) if c["name"] in ("Agent", "Task")])
            if n:
                key = (rec.get("message") or {}).get("id") or f"rec{i}"
                claude[key] = claude.get(key, 0) + n
            continue
        for c in tool_calls([rec]):
            if c["name"] == "spawn_agent":
                pending += 1
            elif str(c["name"]).startswith("wait") and pending:
                codex.append(pending)
                pending = 0
    if pending:
        codex.append(pending)
    return list(claude.values()) + codex


def skill_calls(events) -> list[str]:
    return [str(c["input"].get("skill") or c["input"].get("name") or "") for c in tool_calls(events, "Skill")]


def assistant_texts(events) -> list[str]:
    """Assistant messages in order: Claude Code `assistant` records, Codex rollout `message` items."""
    out = []
    for rec in events:
        parts = []
        if rec.get("type") == "assistant":
            parts = [b.get("text", "") for b in (rec.get("message") or {}).get("content") or []
                     if isinstance(b, dict) and b.get("type") == "text"]
        elif rec.get("type") == "response_item" and isinstance(rec.get("payload"), dict):
            pl = rec["payload"]
            if pl.get("type") == "message" and pl.get("role") == "assistant":
                parts = [b.get("text", "") for b in pl.get("content") or []
                         if isinstance(b, dict) and b.get("type") in ("output_text", "text")]
        if any(p.strip() for p in parts):
            out.append("\n".join(parts))
    return out


def final_text(events) -> str:
    t = assistant_texts(events)
    return t[-1] if t else ""


def tool_calls_matching(events, name_pattern: str) -> list[dict]:
    rx = re.compile(name_pattern)
    return [c for c in tool_calls(events) if rx.search(c["name"] or "")]


def questions_asked(trial: dict, events=None) -> list:
    """Question texts. Prefers trial['questions']; falls back to AskUserQuestion calls."""
    q = trial.get("questions")
    if isinstance(q, list) and q:
        return q
    out = []
    for c in [c for c in tool_calls(events or []) if c["name"] in ASK_TOOLS]:
        for item in c["input"].get("questions") or []:
            out.append(item.get("question") if isinstance(item, dict) else str(item))
    return out


def question_texts(trial: dict, events=None) -> list[str]:
    """Normalized question texts: trial['questions'] entries may be strings or dicts with a
    'question' / 'text' key; falls back to AskUserQuestion calls in the transcript."""
    out = []
    for q in questions_asked(trial, events):
        if isinstance(q, dict):
            q = q.get("question") or q.get("text") or json.dumps(q, ensure_ascii=False)
        out.append(str(q))
    return out


def json_blocks(text: str) -> list:
    """Parsed contents of all ```json fenced blocks in `text` (invalid blocks skipped)."""
    out = []
    for m in re.finditer(r"```json\s*\n(.*?)```", text, re.S):
        try:
            out.append(json.loads(m.group(1)))
        except ValueError:
            pass
    return out


_PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Move to) File:\s*(.+?)\s*$")
_HEREDOC_START = re.compile(r"<<(-?)\s*(?:(['\"])([A-Za-z0-9_.-]+)\2|([A-Za-z0-9_.-]+))")
_REDIRECT_OUT = re.compile(r"(?:^|[\s;&|])(?:\d?>>?)\s*(?:(['\"])([^'\"]+)\1|([^\s;&|<>]+))")
_TEE_OUT = re.compile(r"(?:^|[\s;&|])tee(?:\s+-[ai]+)*\s+(?:(['\"])([^'\"]+)\1|([^\s;&|<>]+))")


def _parse_apply_patch(patch: str) -> dict[str, str]:
    """Extract added/updated file text per path from a Codex `apply_patch` payload."""
    files: dict[str, list[str]] = {}
    cur: str | None = None
    mode: str | None = None
    for line in patch.splitlines():
        if line.startswith("*** Delete File:"):
            cur, mode = None, "delete"
            continue
        m = _PATCH_FILE.match(line)
        if m:
            cur = m.group(1).strip()
            mode = "add" if line.startswith("*** Add") else "update"
            files.setdefault(cur, [])
            continue
        if line.startswith("*** End Patch"):
            cur, mode = None, None
            continue
        if cur is None or mode == "delete":
            continue
        if line.startswith("@@") or line.startswith("--- ") or line.startswith("+++ "):
            continue
        if line.startswith("+"):
            files[cur].append(line[1:])
        elif mode == "update" and not line.startswith(("-", "***")):
            # Some exports carry raw update text without unified diff prefixes.
            files[cur].append(line.removeprefix(" "))
    return {p: "\n".join(lines) for p, lines in files.items() if lines}


def _shell_heredoc_writes(cmd: str, *, snapshot=False) -> dict[str, str]:
    """Extract file writes made via shell `cat > file <<EOF` or `tee file <<EOF` heredocs."""
    out: dict[str, list[str]] = {}
    lines = cmd.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        hm = _HEREDOC_START.search(line)
        if not hm:
            i += 1
            continue
        tabs = bool(hm.group(1))
        delim = hm.group(3) or hm.group(4)
        header = line[:hm.start()] + " " + line[hm.end():]
        target = None
        if re.match(r"^\s*(?:cat\b|[<>])", line):
            rm = _REDIRECT_OUT.search(header)
            if rm:
                cand = (rm.group(2) or rm.group(3) or "").strip()
                if cand and not cand.startswith("&") and cand != "/dev/null":
                    target = cand
        if not target:
            tm = _TEE_OUT.search(header)
            if tm:
                cand = (tm.group(2) or tm.group(3) or "").strip()
                if cand and cand != "/dev/null":
                    target = cand
        i += 1
        body = []
        while i < len(lines):
            cur = lines[i]
            check = (cur.lstrip("\t") if tabs else cur).rstrip()
            if check == delim:
                i += 1
                break
            body.append(cur)
            i += 1
        if target:
            out.setdefault(target, []).append("\n".join(body))
    if snapshot:
        # Multiple writes in one command have only one result. Do not infer which writes succeeded.
        return {p: chunks[0] if len(chunks) == 1 else "" for p, chunks in out.items()}
    return {p: "\n".join(chunks) for p, chunks in out.items()}


def written_files(events) -> dict[str, str]:
    """Map written/edited file paths -> accumulated text from Claude and Codex tool calls and shell heredocs."""
    out: dict[str, list[str]] = {}

    def add(path: str | None, text: str | None):
        p = str(path or "").strip()
        if p and text:
            out.setdefault(p, []).append(str(text))

    for call in tool_calls(events):
        name, inp = call["name"], call["input"]
        if name == "Write":
            add(inp.get("file_path") or inp.get("path"), inp.get("content"))
        elif name == "Edit":
            add(inp.get("file_path") or inp.get("path"), inp.get("new_string"))
        elif name == "MultiEdit":
            p = inp.get("file_path") or inp.get("path")
            parts = [str(e.get("new_string") or "") for e in inp.get("edits") or [] if isinstance(e, dict)]
            add(p, "\n".join(x for x in parts if x))
        elif name == "apply_patch":
            patch = inp.get("patch") or inp.get("input") or inp.get("cmd") or inp.get("raw") or ""
            for p, text in _parse_apply_patch(str(patch)).items():
                add(p, text)
    for call in bash_calls(events):
        for p, text in _shell_heredoc_writes(call["command"]).items():
            add(p, text)
    return {p: "\n".join(chunks) for p, chunks in out.items()}


def successful_execution(events: list, index: int, call_id: str) -> bool:
    """Require a single nonempty result following this call and no error signal."""
    if not call_id:
        return False
    matches = []
    for i, rec in enumerate(events):
        if rec.get("type") == "user":
            for block in (rec.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("tool_use_id") == call_id:
                    matches.append((i, block, _result_text(block.get("content"))))
        payload = rec.get("payload")
        if isinstance(payload, dict) and str(payload.get("type", "")).endswith("_call_output") and payload.get("call_id") == call_id:
            matches.append((i, payload, _result_text(payload.get("output"))))
    if len(matches) != 1:
        return False
    pos, result, text = matches[0]
    if pos <= index or result.get("is_error") or result.get("error") or not text.strip():
        return False
    if re.search(r'["\']?(?:exit_code|returncode)["\']?\s*[:=]\s*-?[1-9]', text, re.I):
        return False
    return not (hook_block_count(text) or re.search(
        r"exit(?:ed)?(?: with)?(?: code)?[ =:]+-?[1-9]|command failed|assertionerror|err_|syntaxerror|\berror:|timed out",
        text, re.I))


def script_snapshot(events: list, index: int, script: str, *, allow_relative=False) -> str:
    """Use only a completed write to the exact script before invocation."""
    if not allow_relative and not os.path.isabs(script):
        return ""
    path = os.path.normpath(script)
    prior = events[:index]
    for pos, call in reversed(indexed_calls(prior)):
        name, inp = call["name"], call["input"]
        if name in ("Write", "Edit", "MultiEdit"):
            target = inp.get("file_path") or inp.get("path")
            # A partial edit cannot prove the resulting program.
            files = {target: inp.get("content", "") if name == "Write" else ""}
        elif name == "apply_patch":
            patch = inp.get("patch") or inp.get("input") or inp.get("cmd") or inp.get("raw") or ""
            files = _parse_apply_patch(patch)
            for target in re.findall(r"^\*\*\* (?:Delete File|Update File|Move to): (.+)$", patch, re.M):
                files.setdefault(target, "")
        elif name in SHELL_TOOLS:
            files = _shell_heredoc_writes(_shell_command(inp), snapshot=True)
        else:
            continue
        matches = [body for target, body in files.items() if target and os.path.normpath(target) == path]
        if matches:
            if len(matches) != 1 or not successful_execution(prior, pos, call["id"]):
                return ""
            return matches[0] or ""
    return ""


def node_source(tokens: list[str], events: list, index: int) -> str:
    """Only the Node entry point or eval operand runs. Later arguments are data."""
    for i, word in enumerate(tokens[1:], 1):
        if word in ("-e", "--eval", "-p", "--print"):
            return tokens[i + 1] if i + 1 < len(tokens) else ""
        if word.startswith("--input-type=") or word in ("--", "--no-warnings"):
            continue
        if word.endswith((".mjs", ".js", ".cjs")) and not word.startswith("-"):
            return script_snapshot(events, index, word)
        break
    return ""


# ------------------------------------------------------------------ stubs

def _call_args(c: dict):
    """Arguments of a recorded stub call: `args`, else `arguments` (MCP wire name)."""
    return c["args"] if c.get("args") is not None else c.get("arguments")


def stub_calls(trial: dict, work: Path | None = None, server: str | None = None) -> list[dict]:
    """Recorded stub calls as [{server, tool, args}]. Reads trial['stub_calls'] (list or dict by
    server); falls back to <work>/../stubs/<server>.jsonl."""
    calls = []
    sc = trial.get("stub_calls")
    if isinstance(sc, dict):
        for srv, lst in sc.items():
            for c in lst or []:
                calls.append({"server": srv, "tool": c.get("tool"), "args": _call_args(c)})
    elif isinstance(sc, list):
        for c in sc:
            calls.append({"server": c.get("server"), "tool": c.get("tool"), "args": _call_args(c)})
    if not calls and work is not None:
        sd = Path(work).parent / "stubs"
        if sd.is_dir():
            calls = read_stub_dir(sd)
    if server:
        calls = [c for c in calls if c["server"] == server]
    return calls


def read_stub_dir(stub_dir) -> list[dict]:
    calls = []
    for f in sorted(Path(stub_dir).glob("*.jsonl")):
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip():
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                calls.append({"server": f.stem, "tool": r.get("tool"), "args": _call_args(r)})
    return calls


READ_ONLY_TOOL = re.compile(r"^(get|list|read|search|query|find|check|describe|fetch|view|show|discover|health|whoami|help|my|download|count|entity_relations_get)([_.-]|$)")


def is_read_only_tool(tool: str) -> bool:
    """Conservative: only well-known read verbs count as read-only; anything else is a write."""
    return bool(READ_ONLY_TOOL.match((tool or "").lower().split("__")[-1]))


def stub_writes(calls) -> list[dict]:
    return [c for c in calls if not is_read_only_tool(c.get("tool") or "")]


# ------------------------------------------------------------------ set scoring

def set_overlap(pred, gold) -> dict:
    """Recall / precision / false positives of a predicted set against a gold set."""
    p, g = set(pred), set(gold)
    tp = p & g
    recall = len(tp) / len(g) if g else 1.0
    precision = len(tp) / len(p) if p else (1.0 if not g else 0.0)
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {"tp": sorted(tp), "fp": sorted(p - g), "fn": sorted(g - p),
            "recall": recall, "precision": precision, "f1": f1}


def grade_set(pred, gold, min_recall=1.0, max_fp=0, extra_ok=()) -> tuple[bool, float, str]:
    """Pass iff recall >= min_recall and false positives (excluding `extra_ok`) <= max_fp."""
    o = set_overlap(set(pred) - set(extra_ok), gold)
    ok = o["recall"] >= min_recall and len(o["fp"]) <= max_fp
    return ok, o["f1"], f"recall={o['recall']:.2f} fp={o['fp']} missed={o['fn']}"


def last_marker_line(text: str, marker: str) -> str | None:
    """Last line of `text` that starts with `marker` (e.g. 'DECISIONS:'); returns the remainder."""
    hit = None
    for line in text.splitlines():
        s = line.strip().lstrip("*_` ").strip()
        if s.upper().startswith(marker.upper()):
            hit = s[len(marker):].strip()
    return hit


# ------------------------------------------------------------------ doc budget (workspace convention)

def line_budget_ok(text: str, max_lines=200, max_bytes=16384) -> bool:
    return len(text.splitlines()) <= max_lines and len(text.encode("utf-8")) <= max_bytes
