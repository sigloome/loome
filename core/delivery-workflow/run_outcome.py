"""What a stopped autopilot run says about itself, and the owner's answers to it (D-45bb8c5c).

A background run writes `RESULT_FILE` in its worktree; without a valid one the host's final message, kept
on the run record (`start_args.last_result`), is shown as it is and marked `structured: false`. Both are
untrusted agent output: bounded, G1-redacted and, for every field of the file, put on one line, so no field
can pass for another part of the question. Nothing is ever derived from the free text of a message.

The record (`start_args.autopilot.outcome` of the run, `outcome` of its HITL item):
`structured`, `outcome` (one of OUTCOMES, null when unstructured), `summary`, `done`, `left`, `evidence`,
`needs` ([{`id`, `kind`, `question`, `why`, `options`, `recommended`}]), `message` (the host's final
message, only when unstructured), `error` ({`code`, `message`, `configuration`} of a failed host, else null).

Standard library only; no file access here except `verify_observed_handoff` which inspects a
worktree via read-only `git -C` commands (`autopilot._result_file` reads the result file).
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

LOOME_ROOT = Path(__file__).resolve().parents[2]
for _path in (str(Path(__file__).resolve().parent), str(LOOME_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import signals as signals_mod  # noqa: E402
from core.handoff import hitl  # noqa: E402

RESULT_FILE = ".loome-result.json"
OUTCOMES = ("done", "blocked", "needs_decision", "nothing_to_do")
ASKING = ("blocked", "needs_decision")          # the run stopped for the owner, whatever it committed
NEED_KINDS = ("decision", "info", "access", "permission")
ANSWER_AND_CONTINUE = "answer and continue"
MAX_NEEDS, MAX_OPTIONS, MAX_LINES = 6, 6, 12
MAX_SUMMARY, MAX_QUESTION, MAX_LINE, MAX_OPTION = 600, 500, 300, 160
MAX_MESSAGE = 4000
MAX_ERROR = 600
DETAILS = "Run details:"                        # starts the mechanics at the end of a question body
UNDELIVERED = "Your earlier answer is kept; the run may not have received it. Once the cause is fixed, `run retry` sends it."
CUT = "(cut; the whole text is in this item's `outcome`)"
# Structural error codes of a host that a person must fix in the configuration; a retry fails the same way.
CONFIG_ERRORS = frozenset({
    "model_not_found", "unsupported_model", "logged_out", "auth_error",
    "billing_error", "billing_hard_limit_reached",
})
# Subset of CONFIG_ERRORS that affect the entire pool (any model), not just one model.
POOL_WIDE_ERRORS = frozenset({"logged_out", "auth_error", "billing_error", "billing_hard_limit_reached"})
# Plain words for the codes a run stops with; a code not listed is shown as it is.
REASONS = {
    "no_commits": "The run ended without a commit.", "head_moved": "The run's folder is on another branch now.",
    "head_unreadable": "The run's folder or its branch cannot be read.",
    "branch_pushed": "The run's branch was pushed, which it must not be.",
    "branch_exists": "The repository already has a branch of that name with other commits.",
    "fetch_back_failed": "The finished branch could not be fetched into the repository.",
    "resume_attempts": "The run stopped unexpectedly again after every automatic resume.",
    "runner": "The agent program ended with an error.", "model_not_found": "The configured model is not available.",
    "unsupported_model": "The configured model is not supported for this account.",
    "logged_out": "The agent host is not signed in.",
    "auth_error": "Authentication with the agent host failed.",
    "billing_error": "The agent host reported a billing error.",
    "billing_hard_limit_reached": "The agent host reached its billing limit.",
    "transient_network": "A transient network error interrupted the run.",
    "timeout": "The run used up its time limit.", "spawn_failed": "The agent program could not be started.",
    "start_failed": "Starting the run failed.", "resume_failed": "Resuming the run failed.",
    "resume_usage": "Resuming the run failed: its prompt file is gone.",
    "no_runner": "No runner is installed for the run's host.",
    "pool_disabled": "The original host is no longer enabled for this task.",
    "environment": "The agent host cannot be used right now; the run waits and starts again by itself.",
    "environment_auto_continue_off": "The agent host cannot be used right now and automatic continuation is off.",
    "environment_rejected": "The agent host rejected the run before it did anything, several times in a row.",
    "environment_attempts": "The agent host kept turning the run down before it did anything.",
    "quota_gate": "Check the previous result or permission decision before resuming.",
    "unsupported_request": "The host cannot enforce this task's access restrictions.",
    "no_session": "The run cannot be resumed: no session was recorded.",
    "quota_attempts": "The run hit the quota limit as often as it may be resumed.",
    "quota_auto_continue_off": "The run hit the quota limit and automatic continuation is off.",
    "needs_decision": "The run needs decisions from you.", "blocked": "The run is blocked.",
    "nothing_to_do": "The run found nothing left to do.",
}

RULES = """\
- Before you stop, whatever the result, write the file `{result}` in this directory's root (do not commit it):
  {{"outcome": "done" | "blocked" | "needs_decision" | "nothing_to_do",
   "summary": "<one or two sentences: where this stands and, if it stopped, the actual problem>",
   "done": ["<what is finished>"], "left": ["<what is not>"], "evidence": "<for nothing_to_do: what shows it>",
   "needs": [{{"kind": "decision" | "info" | "access" | "permission", "question": "<one question>",
              "why": "<what depends on it>", "options": ["<answer>"], "recommended": "<one of the options>"}}]}}
  The owner reads only this and answers each question right there, so write it in the language of the item
  and make every question understandable without opening a document: say what the thing is, not only its id.
  At most {needs} questions; `options` may be empty and `recommended` null. `needs` is empty when you need nothing.
- Before you report that a decision, a link or other information is missing, look for it: the project's
  recorded decisions and the item's record. Before you report work as missing, check the existing branches and
  iterations for it. When the work is already done, the outcome is `nothing_to_do`, and `evidence` names
  the branch, commit or record.
""".format(result=RESULT_FILE, needs=MAX_NEEDS)


def _line(value: Any, limit: int) -> str:
    """One redacted line of untrusted text; anything but a string is empty."""
    if not isinstance(value, str):
        return ""
    text = " ".join("".join(c if c.isprintable() else " " for c in value[:limit * 4]).split())
    text = hitl.redact(text, limit * 4)
    return _ended(text if len(text) <= limit else text[:limit - 1] + "…")


def _ended(text: str) -> str:
    """A text ending in a word like "token" gets a full stop: the redactor would take whatever follows it in
    the question, such as the next label, for the secret."""
    if any(m.end() == len(text) + 2 for m in signals_mod._SECRET_RE.finditer(text + " x")):
        return text.rstrip(" =:\"'") + "."
    return text


def error_tail(text: str) -> str:
    """The end of a host's error output; redacted before the cut, which could drop the word that gives a
    secret away."""
    return hitl.redact(text.strip()[-MAX_MESSAGE * 4:], MAX_MESSAGE * 4)[-MAX_ERROR:]


def _lines(value: Any, count: int, limit: int) -> list[str]:
    out: list[str] = []
    for v in value[:count * 4] if isinstance(value, list) else []:
        line = _line(v, limit)
        if line and line not in out:
            out.append(line)
    return out[:count]


def _need(value: Any) -> dict | None:
    if not isinstance(value, dict):
        return None
    question = _line(value.get("question"), MAX_QUESTION)
    if not question:
        return None
    options = _lines(value.get("options"), MAX_OPTIONS, MAX_OPTION)
    recommended = _line(value.get("recommended"), MAX_OPTION) or None
    if options and recommended not in options:
        recommended = None
    kind = value.get("kind")
    return {"kind": kind if isinstance(kind, str) and kind in NEED_KINDS else "info", "question": question,
            "why": _line(value.get("why"), MAX_LINE), "options": options, "recommended": recommended}


def clean(data: Any) -> dict | None:
    """The bounded record of a result file; None when its outcome or summary is missing or invalid."""
    if not isinstance(data, dict) or not isinstance(data.get("outcome"), str) or data["outcome"] not in OUTCOMES:
        return None
    summary = _line(data.get("summary"), MAX_SUMMARY)
    if not summary:
        return None
    raw = data.get("needs")
    needs = [n for n in map(_need, raw if isinstance(raw, list) else []) if n][:MAX_NEEDS]
    return {"structured": True, "outcome": data["outcome"], "summary": summary,
            "done": _lines(data.get("done"), MAX_LINES, MAX_LINE), "left": _lines(data.get("left"), MAX_LINES, MAX_LINE),
            "evidence": _line(data.get("evidence"), MAX_SUMMARY),
            "needs": [{"id": f"q{i}", **n} for i, n in enumerate(needs, 1)], "message": "", "error": None}


def last_result(text: str = "", code: str = "", message: str = "", *, max_text: int = MAX_MESSAGE) -> dict:
    """What the run record keeps of one execution: the host's final message and its error."""
    code, message = _line(code, 80), _line(message, MAX_ERROR)
    limit = max(2, int(max_text))
    return {"text": _ended(hitl.redact((text or "").strip()[:limit * 4], limit - 1).rstrip()),
            "error": {"code": code or None, "message": message} if code or message else None}


def build(file_data: Any, last: Any) -> dict:
    """The run's outcome: its result file, else its final message; with the host's error either way."""
    last = last if isinstance(last, dict) else {}
    out = clean(file_data)
    if out is None:
        out = {"structured": False, "outcome": None, "summary": "", "done": [], "left": [], "evidence": "",
               "needs": [], "message": str(last.get("text") or "")[:MAX_MESSAGE], "error": None}
    error = last.get("error")
    if isinstance(error, dict):
        out["error"] = {"code": error.get("code"), "message": str(error.get("message") or "")[:MAX_ERROR],
                        "configuration": error.get("code") in CONFIG_ERRORS}
        if out["message"] and _line(out["message"], MAX_ERROR) == out["error"]["message"]:
            out["message"] = ""  # some hosts report an error as the final message too
    return out


def _bullets(head: str, lines: list[str]) -> list[str]:
    return [f"{head}\n" + "\n".join(f"- {x}" for x in lines)] if lines else []


def asks(outcome: dict) -> str | None:
    """The code of a run that stopped for the owner: its own outcome, or `needs_decision` when it calls itself
    finished but still asks something."""
    return outcome["outcome"] if outcome["outcome"] in ASKING else "needs_decision" if outcome["needs"] else None


def lead(outcome: dict, code: str | None = None) -> str:
    """The part of a question the owner needs first. `code` is why the run is `manual` (None: it is ready);
    unless it is the run's own outcome, it comes before what the run says of itself."""
    parts = []
    if code and (code != outcome["outcome"] or not outcome["summary"]):
        parts.append(REASONS.get(code, f"The run stopped ({code})."))
    if outcome["summary"]:
        parts.append(outcome["summary"])
    error = outcome.get("error")
    if error and code:
        parts.append(f"Recorded error: {error['message'] or error['code']}"
                     + ("\nRetrying fails the same way until the configuration is changed." if error["configuration"] else ""))
    if outcome["needs"]:
        rows = []
        for n in outcome["needs"]:
            rows.append(f"{n['id']}. [{n['kind']}] {n['question']}"
                        + (f"\n   Why: {n['why']}" if n["why"] else "")
                        + (f"\n   Options: {' / '.join(n['options'])}" if n["options"] else "")
                        + (f"\n   Recommended: {n['recommended']}" if n["recommended"] else ""))
        parts.append("Questions:\n" + "\n".join(rows))
    if outcome["evidence"]:
        parts.append(f"Evidence: {outcome['evidence']}")
    parts += _bullets("Done:", outcome["done"]) + _bullets("Left:", outcome["left"])
    if outcome["message"]:
        parts.append(f"The run left no structured result. Its final message:\n{outcome['message']}")
    return "\n\n".join(parts)


def body(outcome: dict, code: str | None, details: str, undelivered: bool = False) -> str:
    """The whole question: the lead, then the mechanics, which are never cut. `undelivered`: the owner's
    earlier answer still goes along with the next resume."""
    text = lead(outcome, code)
    if undelivered:
        text += f"\n\n{UNDELIVERED}"
    if not text:
        return details
    room = hitl.MAX_BODY - len(details) - len(DETAILS) - 3
    if len(text) > room:
        text = text[:room - len(CUT) - 2].rstrip() + f"\n{CUT}"
    return f"{text}\n\n{DETAILS}\n{details}"


def check_answers(item: dict, choice: str, pairs: list[str] | None, text: str | None) -> dict | None:
    """The `answer_meta` for an answer to `item`; raises HitlError (usage) and records nothing when it is not
    complete. `pairs` are `<question id>=<option or free text>`; `text` covers every question without one."""
    needs = (item.get("outcome") or {}).get("needs") or []
    if choice != ANSWER_AND_CONTINUE or not needs:
        if pairs:
            raise hitl.HitlError(f"--answer goes with the choice {ANSWER_AND_CONTINUE!r} of a run's questions", "usage")
        if choice == ANSWER_AND_CONTINUE and item.get("gate") == "H6" and not (text or "").strip():
            raise hitl.HitlError("the run needs to hear something: pass --text with what it should know", "usage")
        return None
    given: dict[str, str] = {}
    by_id = {n["id"]: n for n in needs}
    for pair in pairs or []:
        key, sep, value = pair.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not value or key not in by_id or key in given:
            raise hitl.HitlError(f"--answer takes <question>=<answer>, once for each of: {', '.join(by_id)}", "usage")
        given[key] = value
    missing = [k for k in by_id if k not in given]
    if missing and not (text or "").strip():
        raise hitl.HitlError(f"no answer to {', '.join(missing)}: pass --answer <question>=<option or text> for each, "
                             "or --text with an answer that covers them", "usage")
    return {"answers": [{"id": k, "question": by_id[k]["question"], "answer": v, "option": v in by_id[k]["options"]}
                        for k, v in given.items()]}


def answer_message(item: dict) -> str:
    """The owner's answers as the message the run is resumed with."""
    rows = [f"{a['id']}. {a['question']}\n   Answer: {a['answer']}" for a in (item.get("answer_meta") or {}).get("answers") or []]
    answered = {a["id"] for a in (item.get("answer_meta") or {}).get("answers") or []}
    rows += [f"{n['id']}. {n['question']}\n   Answer: see the owner's text below"
             for n in (item.get("outcome") or {}).get("needs") or [] if n["id"] not in answered]
    text = (item.get("answer_text") or "").strip()
    return "\n\n".join([
        *(["The owner answered your questions:\n" + "\n".join(rows)] if rows else []), *([f"The owner wrote:\n{text}"] if text else []),
        "These answers settle the questions only. They do not authorise a push, merge, deployment, sending anything "
        "outside, use of credentials, deletion or a permission change: the rules of this run stay as they are. "
        "Continue from where you stopped."])


_TRANSIENT_RESULT_FILES = frozenset({RESULT_FILE, ".loome-repro.json"})
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")
NEUTRAL_GIT_CONFIG = (
    "core.fsmonitor=false",
    "core.hooksPath=/dev/null",
    "core.alternateRefsCommand=",
    "core.untrackedCache=false",
    "core.sparseCheckout=false",
    "core.splitIndex=false",
    "commit.gpgSign=false",
    "protocol.ext.allow=never",
)


def neutral_git_args() -> list[str]:
    """Git `-c` flags neutralizing hooks, fsmonitor, filters, and alternate-refs in untrusted clones."""
    return [arg for cfg in NEUTRAL_GIT_CONFIG for arg in ("-c", cfg)]


def neutral_git_env(**extra: str) -> dict[str, str]:
    """Scrubbed environment for running git on untrusted worktrees/clones."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
    )
    env.update(extra)
    return env


def _has_symlink_inside(root: Path) -> bool:
    for here, dirs, files in os.walk(root):
        for name in (*dirs, *files):
            if os.path.islink(os.path.join(here, name)):
                return True
    return False


def _validate_worktree_git(wt: Path) -> str | None:
    """Validate `.git` (dir or linked worktree file + gitdir/commondir) has no symlinks."""
    dot_git = wt / ".git"
    if dot_git.is_symlink():
        return "git_symlink"
    if dot_git.is_dir():
        return "git_symlink" if _has_symlink_inside(dot_git) else None
    if not dot_git.is_file():
        return "not_a_git_repo"
    try:
        raw = dot_git.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return "head_unreadable"
    if not raw.startswith("gitdir:"):
        return "not_a_git_repo"
    raw_gd = raw[len("gitdir:"):].strip()
    if not raw_gd:
        return "head_unreadable"
    gd = (wt / raw_gd) if not Path(raw_gd).is_absolute() else Path(raw_gd)
    if gd.is_symlink():
        return "git_symlink"
    if not gd.is_dir():
        return "head_unreadable"
    if _has_symlink_inside(gd):
        return "git_symlink"
    cm_file = gd / "commondir"
    if cm_file.is_symlink():
        return "git_symlink"
    if cm_file.is_file():
        try:
            raw_cd = cm_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return "head_unreadable"
        if not raw_cd:
            return "head_unreadable"
        cd = (gd / raw_cd) if not Path(raw_cd).is_absolute() else Path(raw_cd)
        if cd.is_symlink():
            return "git_symlink"
        if not cd.is_dir():
            return "head_unreadable"
        if _has_symlink_inside(cd):
            return "git_symlink"
    return None


def _lstat_rel(root: Path, rel: str) -> os.stat_result | None:
    """lstat of `root / rel`; None when missing or a parent component is a symlink."""
    cur = root
    for part in rel.split("/")[:-1]:
        cur = cur / part
        try:
            if not stat.S_ISDIR(os.lstat(cur).st_mode):
                return None
        except OSError:
            return None
    try:
        return os.lstat(root / rel)
    except OSError:
        return None


def _run_git_bytes(
    wt: Path, neutral: list[str], git_env: dict[str, str], *args: str, input_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(wt), *neutral, *args],
            input=input_bytes, capture_output=True, timeout=15, env=git_env,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _inspect_dirty_files(
    wt: Path, head_sha: str, neutral: list[str], git_env: dict[str, str],
) -> tuple[list[str], str | None]:
    """Compute dirty paths via neutralized plumbing (`--no-filters`) without running clean filters."""
    ls_tree = _run_git_bytes(wt, neutral, git_env, "ls-tree", "-r", "-z", "--full-tree", head_sha)
    if ls_tree is None or ls_tree.returncode != 0:
        return [], "status_failed"
    before: dict[str, tuple[str, str]] = {}
    for rec in ls_tree.stdout.split(b"\0"):
        if not rec:
            continue
        meta, raw_path = rec.split(b"\t", 1)
        mode_b, _kind_b, sha_b = meta.split(b" ")
        before[raw_path.decode("utf-8", "surrogateescape")] = (mode_b.decode(), sha_b.decode())

    cached = _run_git_bytes(wt, neutral, git_env, "ls-files", "-z", "--cached")
    others = _run_git_bytes(wt, neutral, git_env, "ls-files", "-z", "--others", "--exclude-standard")
    diff_idx = _run_git_bytes(wt, neutral, git_env, "diff-index", "--cached", "--name-only", "-z", head_sha)
    if any(p is None or p.returncode != 0 for p in (cached, others, diff_idx)):
        return [], "status_failed"

    cached_paths = {p.decode("utf-8", "surrogateescape") for p in cached.stdout.split(b"\0") if p}
    other_paths = {p.decode("utf-8", "surrogateescape") for p in others.stdout.split(b"\0") if p}
    dirty: set[str] = {p.decode("utf-8", "surrogateescape") for p in diff_idx.stdout.split(b"\0") if p}

    for rel in other_paths:
        clean_rel = rel.rstrip("/")
        if clean_rel in _TRANSIENT_RESULT_FILES and clean_rel not in before and clean_rel not in cached_paths:
            continue
        if clean_rel:
            dirty.add(clean_rel)

    regular_check: list[tuple[str, str]] = []
    for rel, (exp_mode, exp_sha) in before.items():
        if rel in dirty:
            continue
        if exp_mode == "160000":
            continue
        st = _lstat_rel(wt, rel)
        if st is None:
            dirty.add(rel)
            continue
        if stat.S_ISLNK(st.st_mode):
            if exp_mode != "120000":
                dirty.add(rel)
                continue
            target = os.readlink(wt / rel).encode("utf-8", "surrogateescape")
            h = _run_git_bytes(wt, neutral, git_env, "hash-object", "--no-filters", "--stdin", input_bytes=target)
            if h is None or h.returncode != 0 or h.stdout.decode().strip() != exp_sha:
                dirty.add(rel)
        elif stat.S_ISREG(st.st_mode):
            cur_mode = "100755" if st.st_mode & 0o111 else "100644"
            if cur_mode != exp_mode:
                dirty.add(rel)
                continue
            regular_check.append((rel, exp_sha))
        else:
            dirty.add(rel)

    plain = [(rel, sha) for rel, sha in regular_check if not (rel.startswith('"') or any(c in rel for c in "\n\r"))]
    if plain:
        stdin_b = "".join(f"{rel}\n" for rel, _ in plain).encode("utf-8", "surrogateescape")
        batch = _run_git_bytes(wt, neutral, git_env, "hash-object", "--no-filters", "--stdin-paths", input_bytes=stdin_b)
        if batch is None or batch.returncode != 0:
            return [], "status_failed"
        got = batch.stdout.decode().split()
        if len(got) != len(plain):
            return [], "status_failed"
        for (rel, exp_sha), cur_sha in zip(plain, got):
            if cur_sha != exp_sha:
                dirty.add(rel)
    for rel, exp_sha in regular_check:
        if rel.startswith('"') or any(c in rel for c in "\n\r"):
            try:
                data = (wt / rel).read_bytes()
            except OSError:
                dirty.add(rel)
                continue
            h = _run_git_bytes(wt, neutral, git_env, "hash-object", "--no-filters", "--stdin", input_bytes=data)
            if h is None or h.returncode != 0 or h.stdout.decode().strip() != exp_sha:
                dirty.add(rel)

    return sorted(dirty), None


def verify_observed_handoff(worktree: str | Path | None, base_sha: str | None = None) -> dict[str, Any]:
    """Inspect git commits ahead of `base_sha` and working-tree diff to corroborate `done`.

    Returns `{"commits_ahead": int, "dirty_files": list[str], "verified": bool, ...}`.
    `verified` is True only when `worktree` is a readable git checkout, `base_sha` resolves,
    there is at least 1 commit ahead of `base_sha`, and no uncommitted dirty files remain.
    Uses symlink validation and neutralized git plumbing (`--no-filters`) so untrusted repo
    configs/filters/symlinks never execute.
    """
    if not worktree:
        return {"commits_ahead": 0, "dirty_files": [], "verified": False, "error": "worktree_missing"}
    wt = Path(worktree)
    if wt.is_symlink() or not wt.is_dir():
        return {"commits_ahead": 0, "dirty_files": [], "verified": False, "error": "worktree_missing"}
    if git_err := _validate_worktree_git(wt):
        return {"commits_ahead": 0, "dirty_files": [], "verified": False, "error": git_err}
    neutral = neutral_git_args()
    git_env = neutral_git_env()
    try:
        head = subprocess.run(
            ["git", "-C", str(wt), *neutral, "rev-parse", "--verify", "HEAD"],
            capture_output=True, text=True, timeout=15, env=git_env,
        )
    except (OSError, subprocess.SubprocessError):
        return {"commits_ahead": 0, "dirty_files": [], "verified": False, "error": "git_failed"}
    if head.returncode != 0 or not head.stdout.strip():
        return {"commits_ahead": 0, "dirty_files": [], "verified": False, "error": "head_unreadable"}
    head_sha = head.stdout.strip()
    dirty_files, dirty_err = _inspect_dirty_files(wt, head_sha, neutral, git_env)
    if dirty_err is not None:
        return {"commits_ahead": 0, "dirty_files": [], "verified": False, "head_sha": head_sha, "error": dirty_err}
    commits_ahead = 0
    error: str | None = None
    if base_sha is not None and base_sha != "":
        clean_base = base_sha.strip() if isinstance(base_sha, str) else ""
        if not clean_base or clean_base.startswith("-") or not _HEX_SHA_RE.fullmatch(clean_base):
            error = "bad_base_sha"
        else:
            try:
                cnt = subprocess.run(
                    ["git", "-C", str(wt), *neutral, "rev-list", "--count", "--end-of-options",
                     f"{clean_base}..HEAD"],
                    capture_output=True, text=True, timeout=15, env=git_env,
                )
                if cnt.returncode == 0:
                    commits_ahead = int((cnt.stdout or "0").strip() or 0)
                else:
                    error = "bad_base_sha"
            except (OSError, subprocess.SubprocessError, ValueError):
                error = "rev_list_failed"
    else:
        error = "no_base_sha"
    verified = error is None and commits_ahead > 0 and not dirty_files
    out: dict[str, Any] = {
        "commits_ahead": commits_ahead,
        "dirty_files": dirty_files[:50],
        "verified": verified,
        "head_sha": head_sha,
    }
    if base_sha:
        out["base_sha"] = base_sha
    if error is not None:
        out["error"] = error
    return out
