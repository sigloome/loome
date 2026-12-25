"""Tests as the definition of done (docs/tests.md): select, run and record a work item's tests.

A test names the work item it proves in its own text: the item's alias in the test's name
or tag, e.g. `[WI-1a2b3c4d]` or `[WI-1a2b3c4d.AC2]` for acceptance criterion AC2. Selection
works at file level: by item (files that carry the item's or its children's aliases), by diff
(changed test files, source files mapped to tests, and tests of items whose `scopes` match
the change), or the full suite. Runs are `testrun` records linked `verifies` to the items.

How a repo runs its tests is project config (`delivery.tests.<repo>`), so no runner is
named here. Python standard library only.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

_STORE_DIR = Path(__file__).resolve().parent.parent / "store"
if str(_STORE_DIR) not in sys.path:
    sys.path.append(str(_STORE_DIR))
import model as store_model  # noqa: E402

from data import label, numbers
import full_suite_batch

FULL_SUITE_POLICIES = ("on_merge", "batched", "manual", "scheduled", "never")
TEST_TRIGGERS = ("agent-cron", "launchd", "cron", "manual")
DEFAULT_TEST_TRIGGER = "agent-cron"
OUTCOMES = ("passed", "failed", "no_tests", "error")
TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{1,3}-[0-9a-fA-F]{8})(?:\.([Aa][Cc]\d+))?(?![0-9a-fA-F])")
SMOKE_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:@smoke|\[smoke\]|loome:\s*smoke|@Tag\(\s*[\"']smoke[\"']\s*\)|pytest\.mark\.smoke)(?![A-Za-z0-9_-])",
    re.I,
)
RISK_TAG_RE = re.compile(r"(?<![A-Za-z0-9_-])risk:([a-z][a-z0-9_-]*)(?![A-Za-z0-9_-])", re.I)
COUNT_KEYS = ("total", "passed", "failed", "errors", "skipped")
TAIL_LINES = 30


class TestsError(ValueError):
    def __init__(self, message: str, code: str = "invalid", **extra):
        super().__init__(message)
        self.code = code
        self.extra = extra


# -- config

def repo_config(conf, repo: str) -> dict:
    tests = conf.delivery.get("tests") or {}
    if not isinstance(tests, dict) or repo not in tests:
        known = ", ".join(sorted(tests)) if isinstance(tests, dict) else ""
        raise TestsError(f"no delivery.tests.{repo} in the project config (configured: {known or 'none'})",
                         "usage")
    rc = tests[repo]
    if not isinstance(rc, dict):
        raise TestsError(f"delivery.tests.{repo} must be an object")
    files = rc.get("files")
    if not isinstance(files, list) or not files or not all(isinstance(g, str) and g for g in files):
        raise TestsError(f"delivery.tests.{repo}.files must list the test file globs")
    commands = rc.get("commands") or {}
    if not isinstance(commands, dict) or not commands.get("files") or not commands.get("full"):
        raise TestsError(f"delivery.tests.{repo}.commands needs `files` and `full` command templates")
    policy = rc.get("full_suite", "on_merge")
    if policy not in FULL_SUITE_POLICIES:
        raise TestsError(f"delivery.tests.{repo}.full_suite must be one of {', '.join(FULL_SUITE_POLICIES)}")
    if policy == "scheduled" and not rc.get("schedule"):
        raise TestsError(f"delivery.tests.{repo}.full_suite is scheduled but no `schedule` is set")
    for rule in rc.get("map", []):
        if not (isinstance(rule, dict) and rule.get("from") and rule.get("to")):
            raise TestsError(f"delivery.tests.{repo}.map entries need `from` (regex) and `to`")
        compiled = compile_re(rule["from"], f"delivery.tests.{repo}.map from")
        refs = [int(n) for n in re.findall(r"\\(\d+)", rule["to"])]
        if refs and max(refs) > compiled.groups:
            raise TestsError(f"delivery.tests.{repo}.map to {rule['to']!r} names a group `from` doesn't have")
    if rc.get("count"):
        compile_re(rc["count"], f"delivery.tests.{repo}.count")
    risk = rc.get("risk", [])
    if not isinstance(risk, list):
        raise TestsError(f"delivery.tests.{repo}.risk must be a list")
    for entry in risk:
        if not (isinstance(entry, dict) and isinstance(entry.get("glob"), str) and entry["glob"]
                and isinstance(entry.get("tags"), list) and entry["tags"]
                and all(isinstance(t, str) and t for t in entry["tags"])):
            raise TestsError(f"delivery.tests.{repo}.risk entries need `glob` and non-empty `tags` list")
    quarantine = rc.get("quarantine", [])
    if not isinstance(quarantine, list) or not all(isinstance(q, str) and q for q in quarantine):
        raise TestsError(f"delivery.tests.{repo}.quarantine must be a list of path globs")
    out = {**rc, "full_suite": policy}
    raw_batched = rc.get("batched")
    if raw_batched is not None or policy == "batched":
        try:
            out["batched"] = full_suite_batch.validate_batched_config(raw_batched)
        except ValueError as exc:
            raise TestsError(f"delivery.tests.{repo}.batched: {exc}") from exc
    return out


def compile_re(pattern: str, what: str) -> re.Pattern:
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise TestsError(f"{what} is not a valid regex: {exc}") from exc


def _resolve_state_root(state_root: Path | None = None) -> Path | None:
    if state_root is not None:
        return state_root
    try:
        import config as cfg
        return cfg.state_root()
    except Exception:
        return None


def policy(conf, repo: str, trigger: str | None = None, *, state_root: Path | None = None) -> dict:
    rc = repo_config(conf, repo)
    p = rc["full_suite"]
    is_small = False
    batched_timings = None
    if p == "batched":
        sr = _resolve_state_root(state_root)
        try:
            state = full_suite_batch.load_state(sr, repo) if sr is not None else {}
        except ValueError as exc:
            raise TestsError(str(exc), "config") from exc
        batched_timings = full_suite_batch.effective_timings(rc.get("batched"), state)
        is_small = bool(batched_timings["is_small_suite"])
    required = {
        "merge": p == "on_merge" or (p == "batched" and is_small),
        "schedule": p == "scheduled",
        "manual": False,
    }
    out = {"repo": repo, "full_suite": p, "schedule": rc.get("schedule")}
    if batched_timings is not None:
        out["batched"] = batched_timings
    if trigger:
        if trigger not in required:
            raise TestsError(f"unknown trigger {trigger!r}; use merge, schedule or manual", "usage")
        out["trigger"] = trigger
        out["full_required"] = required[trigger]
    return out


_CRON_TOKEN_RE = re.compile(r"[0-9*,/-]+")


def _safe_repo_id(repo: str) -> str:
    """Sanitize repo name for LaunchAgent label/filename (no path separators or '..')."""
    return re.sub(r"[^A-Za-z0-9_-]+", "-", repo).strip("-") or "repo"


def _schedule_spec(schedule: str) -> tuple[str, dict[str, int], bool, bool]:
    """Turn a schedule string ('daily', 'weekly', 'hourly', or 5-field cron) into
    (cron_expr, launchd_cal, cron_fallback, launchd_fallback)."""
    raw = schedule.strip()
    low = raw.lower()
    if low == "daily":
        return "0 3 * * *", {"Hour": 3, "Minute": 0}, False, False
    if low == "weekly":
        return "0 3 * * 0", {"Hour": 3, "Minute": 0, "Weekday": 0}, False, False
    if low == "hourly":
        return "0 * * * *", {"Minute": 0}, False, False
    if "\n" not in schedule and "\r" not in schedule:
        parts = raw.split()
        if len(parts) == 5 and all(_CRON_TOKEN_RE.fullmatch(p) for p in parts):
            cron_expr = " ".join(parts)
            cal: dict[str, int] = {}
            exact = True
            for tok, key in (
                (parts[3], "Month"),
                (parts[2], "Day"),
                (parts[4], "Weekday"),
                (parts[1], "Hour"),
                (parts[0], "Minute"),
            ):
                if tok.isdigit():
                    cal[key] = int(tok)
                elif tok != "*":
                    exact = False
            if exact and cal:
                return cron_expr, cal, False, False
            return cron_expr, {"Hour": 3, "Minute": 0}, False, True
    return "0 3 * * *", {"Hour": 3, "Minute": 0}, True, True


def trigger_setup(conf, repo: str, mode: str = DEFAULT_TEST_TRIGGER,
                  repo_dir: str | None = None) -> dict:
    """Print-only setup payload for scheduled full-suite runs; never writes OS or host schedules."""
    rc = repo_config(conf, repo)
    if mode not in TEST_TRIGGERS:
        raise TestsError(f"unknown trigger mode {mode!r}; use {', '.join(TEST_TRIGGERS)}", "usage")
    command = rc["commands"]["full"]
    schedule = rc.get("schedule") or "daily"
    full_suite = rc["full_suite"]
    out: dict = {
        "repo": repo,
        "mode": mode,
        "schedule": schedule,
        "full_suite": full_suite,
        "command": command,
        "print_only": True,
    }
    if repo_dir:
        out["repo_dir"] = repo_dir
    where = repo_dir or f"the {repo} repository"
    work_dir = repo_dir or f"/path/to/{repo}"
    repo_q = shlex.quote(repo)
    if mode == "agent-cron":
        out["prompt"] = (
            f"Run the scheduled ({schedule}) full test suite for {repo} in {where}: `{command}`. "
            "If any test fails or a newly skipped test appears, record a follow-up item in loome work items "
            "(`delivery.py work-item add --source manual ...`) with the failing or skipped test names and "
            "error summary, and report the failure details."
        )
        out["instructions"] = (
            f"Print-only (not installed). Schedule a recurring ({schedule}) task in your host "
            "(for example via `/schedule` or recurring automation) using the prompt above. "
            f"Reconfigure anytime with `delivery.py test trigger --repo {repo_q} --mode <mode>`."
        )
        return out
    cron_expr, cal, cron_fallback, launchd_fallback = _schedule_spec(schedule)
    if mode == "launchd":
        safe_repo = _safe_repo_id(repo)
        label_name = f"com.loome.test.{safe_repo}"
        plist_path = f"~/Library/LaunchAgents/{label_name}.plist"
        cal_xml = "".join(f"<key>{k}</key><integer>{v}</integer>" for k, v in cal.items())
        out["path"] = plist_path
        out["content"] = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0">\n'
            "<dict>\n"
            f"  <key>Label</key><string>{xml_escape(label_name)}</string>\n"
            f"  <key>WorkingDirectory</key><string>{xml_escape(work_dir)}</string>\n"
            "  <key>ProgramArguments</key>\n"
            "  <array>\n"
            "    <string>/bin/sh</string>\n"
            "    <string>-c</string>\n"
            f"    <string>{xml_escape(command)}</string>\n"
            "  </array>\n"
            f"  <key>StartCalendarInterval</key><dict>{cal_xml}</dict>\n"
            "</dict>\n"
            "</plist>\n"
        )
        out["load_command"] = f"launchctl load -w {plist_path}"
        instr = (
            f"Print-only (not installed). Save `content` to {plist_path} (adjust WorkingDirectory if needed) "
            f"and run `{out['load_command']}`."
        )
        if launchd_fallback:
            out["schedule_fallback"] = True
            instr += (
                f" Note: schedule {schedule!r} could not be mapped exactly to launchd StartCalendarInterval; "
                "defaulted to daily 03:00 (Hour=3, Minute=0) — adjust manually."
            )
        out["instructions"] = instr
        return out
    if mode == "cron":
        for field_name, val in (("repo_dir", work_dir), ("command", command),
                                ("schedule", schedule), ("cron_expr", cron_expr)):
            if "\n" in val or "\r" in val:
                raise TestsError(f"cron {field_name} must be single-line (CR/LF not allowed)", "usage")
        out["entry"] = f"{cron_expr} cd {shlex.quote(work_dir)} && ({command}) >/dev/null 2>&1"
        instr = (
            f"Print-only (not installed). Run `crontab -e` and add the entry above "
            f"to execute the {schedule} full test suite for {repo}."
        )
        if cron_fallback:
            out["schedule_fallback"] = True
            instr += (
                f" Note: schedule {schedule!r} could not be mapped to a 5-field cron expression; "
                "defaulted to `0 3 * * *` (daily 03:00) — adjust manually."
            )
        out["instructions"] = instr
        return out
    out["instructions"] = (
        f"Run on demand in {where}: `{command}`. "
        "If any test fails or a newly skipped test appears, record it in loome work items and investigate."
    )
    return out


# -- globs and git

def glob_re(pattern: str) -> re.Pattern:
    """A path glob: `**/` any directories (or none), `**` anything, `*` and `?` within one segment."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def matches(path: str, globs) -> bool:
    return any(glob_re(g).match(path) for g in globs or ())


def git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise TestsError(f"git {' '.join(args)} failed in {root}: {proc.stderr.strip()[:300]}", "git")
    return proc.stdout


def paths(text: str) -> list[str]:
    """NUL-separated git output (-z), so no path quoting."""
    return [x for x in text.split("\0") if x]


def repo_files(root: Path) -> list[str]:
    """Tracked plus untracked, not ignored, files that exist, relative to `root`."""
    names = set(paths(git(root, "ls-files", "-z"))) | set(paths(git(root, "ls-files", "-z", "--others",
                                                                     "--exclude-standard")))
    return sorted(n for n in names if (root / n).is_file())


def changed_files(root: Path, base: str) -> list[str]:
    """Changed since the merge base with `base`, plus uncommitted and untracked changes, relative to `root`."""
    names = set(paths(git(root, "diff", "-z", "--relative", "--name-only", f"{base}...HEAD")))
    names |= set(paths(git(root, "diff", "-z", "--relative", "--name-only", "HEAD")))
    names |= set(paths(git(root, "ls-files", "-z", "--others", "--exclude-standard")))
    return sorted(names)


def current_branch(root: Path) -> str | None:
    """The checked-out branch, or None when HEAD is detached or not a repository."""
    try:
        name = git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    except TestsError:
        return None
    return None if name in ("", "HEAD") else name


def tracked_state(root: Path) -> tuple:
    """HEAD and the tracked changes (untracked files excluded: a suite may write artifacts)."""
    try:
        return (git(root, "rev-parse", "HEAD").strip(), git(root, "status", "--porcelain", "--untracked-files=no"),
                git(root, "diff", "HEAD"))
    except TestsError:
        return (None, "", "")


def resolve_commit(root: Path, commit: str) -> str:
    """A short or symbolic commit as the full SHA; one the checkout cannot resolve stays as given."""
    try:
        return git(root, "rev-parse", "--verify", f"{commit}^{{commit}}").strip()
    except TestsError:
        return commit


def head_commit(root: Path) -> tuple[str | None, bool]:
    try:
        commit = git(root, "rev-parse", "HEAD").strip()
    except TestsError:
        commit = None
    try:
        dirty = bool(git(root, "status", "--porcelain").strip())
    except TestsError:
        dirty = False
    return commit, dirty


# -- items and tokens

TESTABLE_KINDS = ("work_item", "decision", "check")


def item_tokens(db, ref: str) -> tuple[dict, dict]:
    """The item and {ALIAS (upper case): record} for it and, for a work_item, its direct children."""
    rec = db.get(ref)
    if rec["kind"] not in TESTABLE_KINDS:
        raise TestsError(f"{label(rec)} is a {rec['kind']}; tests prove work items, decisions or checks", "usage")
    found = {rec["alias"].upper(): rec}
    if rec["kind"] == "work_item":
        for child in db.q(kind="work_item", parent=rec["id"]):
            found[child["alias"].upper()] = child
    return rec, found


# Tests name items by alias (it is unique and outlives imports), so outputs keep aliases as
# the tokens and say beside them which of the user's numbers each one is.

def item_names(records) -> list[dict]:
    """{number, full_number, alias} per item, the user's number first (alias only without one)."""
    return sorted(({**numbers(r), "alias": r["alias"]} for r in records),
                  key=lambda r: (r.get("full_number") or r.get("number") or "", r["alias"]))


def spoken(rec: dict) -> str:
    """An item in a message: the user's number, with the alias its tests use."""
    return f"{label(rec)} (alias {rec['alias']})" if numbers(rec) else rec["alias"]


def scan(root: Path, files: list[str]) -> dict:
    """{path: {alias: [criteria]}} for each test file that names any alias."""
    out = {}
    for name in files:
        try:
            text = (root / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        hits: dict[str, set] = {}
        for m in TOKEN_RE.finditer(text):
            crit = hits.setdefault(m.group(1).upper(), set())
            if m.group(2):
                crit.add(m.group(2).upper())
        if hits:
            out[name] = {k: sorted(v) for k, v in hits.items()}
    return out


def scan_tags(root: Path, files: list[str]) -> dict:
    """{path: {"smoke": bool, "risk": [tags]}} for test files carrying smoke or risk:<tag> markers."""
    out = {}
    for name in files:
        try:
            text = (root / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        smoke = bool(SMOKE_RE.search(text))
        risk = sorted({m.group(1).lower() for m in RISK_TAG_RE.finditer(text)})
        if smoke or risk:
            out[name] = {"smoke": smoke, "risk": risk}
    return out


def last_failed_files(db, repo: str, stage: str = "diff") -> set[str]:
    """Files that failed or flaked in the latest non-red run of `stage` for `repo` (SEL-4)."""
    runs = sorted(
        (r for r in db.q(kind="testrun")
         if r["data"].get("repo") == repo
         and r["data"].get("mode") == stage
         and r["data"].get("expect") != "fail"),
        key=lambda r: r["id"],
    )
    if not runs:
        return set()
    last = runs[-1]["data"]
    out: set[str] = set()
    run_files = [f for f in (last.get("files") or ()) if isinstance(f, str)]
    failed_files = last.get("failed_files")
    if isinstance(failed_files, (list, tuple, set)):
        out.update(f for f in failed_files if isinstance(f, str))
    elif last.get("outcome") == "failed":
        out.update(run_files)
    flaky = last.get("flaky")
    if flaky is True:
        out.update(run_files)
    elif isinstance(flaky, (list, tuple, set)):
        out.update(f for f in flaky if isinstance(f, str))
    return out


def scope_matches(scopes: list[str], repo: str, rel: str) -> bool:
    """True when any `<repo>:<glob>` or `<repo>@<branch>:<glob>` scope in `scopes` covers `repo:rel`."""
    if not repo or not rel:
        return False
    for s in scopes or ():
        if not isinstance(s, str) or ":" not in s:
            continue
        s_repo, _s_branch, g = store_model.parse_scope(s)
        if s_repo == repo and (g in ("", "**") or glob_re(g).match(rel)):
            return True
    return False


def scope_aliases(db, repo: str, paths: list[str], *,
                  kinds: tuple[str, ...] = ("work_item",),
                  closed_statuses: tuple[str, ...] = ("done", "cancelled", "declined", "duplicate", "archived")) -> dict:
    """{ALIAS: (record, [paths])} for records of `kinds` whose scopes (`<repo>:<glob>`) match a path."""
    unique_paths = list(dict.fromkeys(paths))
    if not repo or not unique_paths:
        return {}
    out: dict[str, tuple[dict, list[str]]] = {}
    for kind in kinds:
        for rec in db.q(kind=kind):
            if closed_statuses and rec["data"].get("status") in closed_statuses:
                continue
            scopes = rec["data"].get("scopes", [])
            hit = [p for p in unique_paths if scope_matches(scopes, repo, p)]
            if hit:
                out[rec["alias"].upper()] = (rec, hit)
    return out


# -- selection

def select(conf, db, repo: str, root: Path, item: str | None = None, base: str | None = None,
           full: bool = False) -> dict:
    rc = repo_config(conf, repo)
    root = root.resolve()
    if sum(bool(x) for x in (item, base, full)) != 1:
        raise TestsError("choose exactly one of --item, --diff or --full", "usage")
    test_files = [f for f in repo_files(root) if matches(f, rc["files"])]
    quarantine_globs = rc.get("quarantine") or []
    quarantined = sorted(f for f in test_files if matches(f, quarantine_globs))
    quarantine_set = set(quarantined)
    out = {"repo": repo, "root": str(root), "full_suite": rc["full_suite"], "items": [], "files": [],
           "reasons": {}, "sel_reasons": {}, "unmapped": [], "criteria": {},
           "quarantined": quarantined, "risk_omitted": 0}
    if full:
        out.update(mode="full", command=rc["commands"]["full"])
        return out
    reasons: dict[str, list] = {}
    sel_ids: dict[str, set[str]] = {}

    def pick(path: str, sel_id: str, why: str) -> bool:
        if path in quarantine_set:
            return False
        reasons.setdefault(path, []).append(why)
        sel_ids.setdefault(path, set()).add(sel_id)
        return True

    if item:
        rec, tokens = item_tokens(db, item)
        out.update(mode="item", items=sorted(r["alias"] for r in tokens.values()),
                   item_names=item_names(tokens.values()))
        for path, hits in scan(root, test_files).items():
            for key in sorted(set(hits) & set(tokens)):
                alias = tokens[key]["alias"]
                if pick(path, "SEL-2", f"names {spoken(tokens[key])}"):
                    for c in hits[key]:
                        out["criteria"].setdefault(f"{alias}.{c}", []).append(path)
    else:
        direct_or_risk: set[str] = set()
        out.update(mode="diff", base=base)
        changed = changed_files(root, base)
        out["changed"] = changed
        triggers = [p for p in changed if matches(p, rc.get("full_triggers"))]
        escalate_triggers = rc["full_suite"] != "batched" or bool(
            (rc.get("batched") or {}).get("escalate_on_merge", False)
        )
        if triggers and escalate_triggers:
            out.update(mode="full", command=rc["commands"]["full"], full_reason=triggers)
            return out
        if triggers:
            out["deferred_full_triggers"] = triggers
        test_set = set(test_files)
        ignore = rc.get("ignore") or []
        sources = []
        for path in changed:
            if path in test_set:
                pick(path, "SEL-2", "changed")
            elif not matches(path, ignore) and (root / path).is_file():  # a deleted file needs no test
                sources.append(path)
        for path in sources:
            mapped = False
            for rule in rc.get("map", []):
                m = re.fullmatch(rule["from"], path)
                if not m:
                    continue
                try:
                    target = m.expand(rule["to"])
                except (re.error, IndexError) as exc:
                    raise TestsError(f"delivery.tests.{repo}.map to {rule['to']!r}: {exc}") from exc
                if target in test_set and pick(target, "SEL-2", f"maps from {path}"):
                    mapped = True
            if not mapped:
                out["unmapped"].append(path)
        scoped = scope_aliases(db, repo, sources)
        # Only in-force shared decisions and active derived checks participate in SEL-2 scope matching.
        dec_scoped = {
            k: v for k, v in scope_aliases(db, repo, sources, kinds=("decision",),
                                           closed_statuses=("proposed", "rejected")).items()
            if v[0]["data"].get("scope") != "person"
        }
        scoped.update(dec_scoped)
        scoped.update(scope_aliases(db, repo, sources, kinds=("check",),
                                    closed_statuses=("draft", "suspect", "retired")))
        if scoped:
            out["items"] = sorted(rec["alias"] for rec, _ in scoped.values())
            out["item_names"] = item_names(rec for rec, _ in scoped.values())
            covered = set()
            for path, hits in scan(root, test_files).items():
                for key in sorted(set(hits) & set(scoped)):
                    rec, paths = scoped[key]
                    if pick(path, "SEL-2", f"names {spoken(rec)}, whose scope has the change"):
                        covered.update(paths)
            out["unmapped"] = [p for p in out["unmapped"] if p not in covered]
        direct_or_risk.update(reasons)
        # SEL-6: risk-tagged tests matching changed source paths' risk tags.
        hit_risk_tags: set[str] = set()
        for path in sources:
            for rr in rc.get("risk", []):
                if glob_re(rr["glob"]).match(path):
                    hit_risk_tags.update(t.lower() for t in rr["tags"])
        if hit_risk_tags:
            out["risk_tags_hit"] = sorted(hit_risk_tags)
        tag_hits = scan_tags(root, test_files)
        all_risk_files = {p for p, t in tag_hits.items() if t["risk"] and p not in quarantine_set}
        for path, tags in tag_hits.items():
            overlap = sorted(set(tags["risk"]) & hit_risk_tags)
            if overlap and pick(path, "SEL-6", f"risk tag {', '.join(overlap)}"):
                direct_or_risk.add(path)
        # SEL-4: tests that failed or flaked in the last diff run.
        for path in sorted(last_failed_files(db, repo, stage="diff")):
            if path in test_set:
                pick(path, "SEL-4", "failed in last run")
        # SEL-5: main-usage smoke set.
        for path, tags in tag_hits.items():
            if tags["smoke"]:
                pick(path, "SEL-5", "smoke")
        out["risk_omitted"] = len(all_risk_files - set(reasons))
    out["files"] = sorted(reasons)
    out["reasons"] = {k: reasons[k] for k in out["files"]}
    out["sel_reasons"] = {k: sorted(sel_ids[k]) for k in out["files"]}
    # SEL-12: empty selection, or only smoke/last-failures matched while unmapped sources exist.
    if not out["files"] or (not item and out["unmapped"] and not direct_or_risk):
        if item:
            msg = "no tests selected: write the item's tests first, or run the full suite"
        elif out["files"]:
            msg = "no change-covering tests selected for this diff (smoke/last-failures cannot mask unmapped sources); see unmapped"
        else:
            msg = "no tests selected for this diff; see unmapped"
        raise TestsError(msg, "empty_selection",
                         unmapped=out["unmapped"], items=out["items"], item_names=out.get("item_names", []),
                         quarantined=quarantined)
    out["command"] = render(rc["commands"]["files"], out["files"])
    return out


def render(template: str, files: list[str]) -> str:
    """{files}: shell-quoted paths; {names}: comma-joined file names without extension."""
    names = ",".join(dict.fromkeys(Path(f).name.split(".")[0] for f in files))
    return template.replace("{files}", " ".join(shlex.quote(f) for f in files)).replace("{names}", shlex.quote(names))


# -- running and recording

def parse_counts(pattern: str | None, output: str) -> dict:
    if not pattern:
        return {}
    found = list(re.finditer(pattern, output, re.MULTILINE))
    if not found:
        return {}
    groups = found[-1].groupdict()
    counts = {k: int(v) for k, v in groups.items() if k in COUNT_KEYS and v is not None and v.isdigit()}
    if "total" not in counts and "passed" in counts:
        counts["total"] = sum(counts.get(k, 0) for k in ("passed", "failed", "errors", "skipped"))
    return counts


def outcome_of(exit_code: int, counts: dict, timed_out: bool = False) -> str:
    """failed: tests ran and some failed. error: the command failed without a counted test failure."""
    total = counts.get("total")
    if timed_out:
        return "error"
    if exit_code != 0:
        if counts.get("failed", 0) + counts.get("errors", 0) > 0:
            return "failed"
        if "failed" in counts or "errors" in counts or not total:
            return "error"
        return "failed"
    if not total or total - counts.get("skipped", 0) <= 0:
        return "no_tests"
    return "passed"


def run(conf, db, sel: dict, *, verifies: list[str], expect: str, by: str | None,
        transcript: str | None, trigger: str | None, timeout: int | None, log_dir: Path | None,
        state_root: Path | None = None) -> dict:
    rc = repo_config(conf, sel["repo"])
    root = Path(sel["root"])
    commit, dirty = head_commit(root)
    before = tracked_state(root)
    started = time.time()
    started_at = iso(started)
    # Own process group, so a timeout stops the whole command, not only the shell.
    proc = subprocess.Popen(sel["command"], shell=True, cwd=root, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        os.killpg(proc.pid, signal.SIGKILL)
        out, err = proc.communicate()
    output, code = (out or "") + (err or ""), proc.returncode
    if timed_out:
        output += f"\n[loome: timed out after {timeout}s]"
    duration = round(time.time() - started, 3)
    counts = parse_counts(rc.get("count"), output)
    outcome = outcome_of(code, counts, timed_out)
    # The record names the commit and tree the run started on; if they moved, it proves nothing.
    drifted = tracked_state(root) != before
    if drifted:
        outcome = "error"
        output += "\n[loome: HEAD or the tracked files changed while the tests ran]"
    data = {"repo": sel["repo"], "mode": sel["mode"], "items": sel.get("items", []), "base": sel.get("base"),
            "files": sel.get("files", []), "command": sel["command"], "exit_code": code, "counts": counts,
            "outcome": outcome, "expect": expect, "commit": commit, "dirty": dirty,
            # What the `tests` gate reads (gates.py): only `source: run` counts, and it is set only here.
            "source": "run", "root": str(root), "branch": current_branch(root),
            "started_at": started_at, "ended_at": iso(time.time()),
            "duration_s": duration, "output_tail": output.splitlines()[-TAIL_LINES:]}
    if drifted:
        data["changed_during_run"] = True
    for extra_key in ("sel_reasons", "unmapped", "quarantined", "risk_tags_hit"):
        if sel.get(extra_key):
            data[extra_key] = sel[extra_key]
    if sel.get("mode") == "diff" and "risk_omitted" in sel:
        data["risk_omitted"] = sel["risk_omitted"]
    res = record(conf, db, data, verifies=verifies, by=by, transcript=transcript, trigger=trigger,
                 log_text=output, log_dir=log_dir)
    if sel.get("mode") == "full" and expect != "fail":
        sr = _resolve_state_root(state_root)
        if sr is not None:
            try:
                full_suite_batch.record_full_result(
                    sr,
                    sel["repo"],
                    commit if not dirty else None,
                    duration_s=duration,
                    outcome=outcome,
                    started_at=dt.datetime.fromtimestamp(started, tz=dt.timezone.utc),
                )
            except Exception:
                pass
    return res


def record(conf, db, data: dict, *, verifies: list[str], by: str | None, transcript: str | None,
           trigger: str | None, log_text: str | None = None, log_dir: Path | None = None,
           env: str | None = None) -> dict:
    if data.get("outcome") not in OUTCOMES:
        raise TestsError(f"outcome must be one of {', '.join(OUTCOMES)}", "usage")
    counts = data.get("counts") or {}
    if data["outcome"] == "passed" and (counts.get("total") or 0) - counts.get("skipped", 0) <= 0:
        # Zero or uncounted tests never pass (docs/tests.md, "Recording runs").
        data = {**data, "outcome": "no_tests"}
    targets = [db.get(ref) for ref in verifies]
    for t in targets:
        if t["kind"] not in TESTABLE_KINDS:
            raise TestsError(f"{label(t)} is a {t['kind']}; a run verifies work items, decisions or checks", "usage")
    total = data.get("counts", {}).get("total")
    data = {**data, "title": f"{data['mode']} tests of {data['repo']}: {data['outcome']}"
                             + (f" ({total})" if total is not None else ""),
            "verifies": [t["alias"] for t in targets], "at": now()}
    if conf.project:
        data["project"] = conf.project
    for key, value in (("by", by), ("transcript", transcript), ("trigger", trigger), ("env", env)):
        if value:
            data[key] = value
    if log_text is not None and log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
        log = log_dir / f"{stamp}-{re.sub(r'[^A-Za-z0-9_.-]', '_', data['repo'])}-{uuid.uuid4().hex[:6]}.log"
        log.write_text(log_text, encoding="utf-8")
        data["log"] = str(log)
    rec = db.add("testrun", data)["record"]
    for t in targets:
        db.link(rec["id"], "verifies", t["id"])
    return {"id": rec["id"], "alias": rec["alias"], **{k: rec["data"].get(k) for k in
            ("repo", "mode", "outcome", "expect", "counts", "exit_code", "commit", "dirty", "files",
             "verifies", "log")}, "item_names": item_names(targets),  # who `verifies` names
            "met_expectation": met(rec["data"])}


def met(run_data: dict) -> bool:
    """A green run passed; a red run (a bug's reproduction before the fix) failed on its tests."""
    if run_data.get("expect") == "fail":
        counts = run_data.get("counts") or {}
        # When the count shows failures, an errored test alone is not a reproduction.
        return run_data.get("outcome") == "failed" and ("failed" not in counts or counts["failed"] > 0)
    return run_data.get("outcome") == "passed"


def now() -> str:
    return iso(time.time())


def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


class RunLookup:
    """What the `tests` gate asks about runs: a record by alias, and whether a repo has a test command.

    `gates.check` takes any object with these two methods; this one reads the store and project config.
    """

    def __init__(self, db, conf=None):
        self.db, self.conf = db, conf

    @classmethod
    def open(cls, config: str | None = None, db: str | None = None, cwd=None, no_sync: bool = False) -> "RunLookup":
        """The current store and config; `cwd` (a checkout) supplies the config only when the working
        directory gives none."""
        import config as cfg
        import data as data_mod
        try:
            conf = cfg.load(config)
            if conf.path is None and cwd:
                conf = cfg.load(config, cwd=Path(cwd))
        except cfg.ConfigError:
            conf = None
        return cls(data_mod.Data(db, no_sync=no_sync), conf)

    def get(self, alias: str) -> dict | None:
        """The `testrun` record's data, or None for an unknown alias or another kind of record."""
        from data import DataError
        try:
            rec = self.db.get(alias)
        except DataError:
            return None
        return rec["data"] if rec.get("kind") == "testrun" else None

    def registered(self, repo: str) -> bool | None:
        """Does the project config give `repo` a runnable test command? False only when a project config file
        was loaded and `delivery.tests` is absent or an object without that repo. A usable entry is True;
        no config file, a `tests` that is not an object, or an entry that cannot run is None (unknown)."""
        if self.conf is None or self.conf.path is None:
            return None
        tests = self.conf.delivery.get("tests")
        if tests is None:
            return False
        if not isinstance(tests, dict):
            return None
        if repo not in tests:
            return False
        try:
            repo_config(self.conf, repo)
        except TestsError:
            return None
        return True

    def default_repo(self) -> str | None:
        """The one repo `delivery.tests` registers, for a command that can be run as printed."""
        tests = self.conf.delivery.get("tests") if self.conf is not None else None
        return next(iter(tests)) if isinstance(tests, dict) and len(tests) == 1 else None

    def verifies(self, data: dict, requirement_id: str) -> bool | None:
        """Does the run verify the work item or one of its children? None: not in the store."""
        from data import DataError
        try:
            _, tokens = item_tokens(self.db, requirement_id)
        except (DataError, TestsError):
            return None
        return bool({str(a).upper() for a in data.get("verifies") or []} & set(tokens))


# -- status: the rubric's mechanical part

def status(conf, db, ref: str, repo: str | None = None, root: Path | None = None) -> dict:
    """What the rubric can check mechanically for one item: tests, criteria, runs, red-then-green."""
    rec, tokens = item_tokens(db, ref)
    d = rec["data"]
    # testrun IDs are UUIDv7, so ID order is creation order.
    runs = sorted((r for r in db.q(kind="testrun")
                   if {v.upper() for v in r["data"].get("verifies", [])} & set(tokens)),
                  key=lambda r: r["id"])
    out = {"item": {**numbers(rec), "id": rec["id"], "alias": rec["alias"], "kind": rec["kind"], "title": d.get("title"),
                    "type": d.get("type") or d.get("work_type"),
                    "work_type": d.get("work_type") or d.get("type")},
           "aliases": sorted(r["alias"] for r in tokens.values()),
           "item_names": item_names(tokens.values()), "runs": [summary(r) for r in runs], "missing": []}
    # Criteria are numbered by position; a {"id": "ACn"} entry names its own number.
    criteria = []
    for i, c in enumerate(x for x in d.get("acceptance", []) if isinstance(x, (str, dict))):
        cid = str(c.get("id") or "").upper() if isinstance(c, dict) else ""
        criteria.append(cid if re.fullmatch(r"AC\d+", cid) else f"AC{i + 1}")
    criteria = list(dict.fromkeys(criteria))
    if repo:
        rc = repo_config(conf, repo)
        base = (root or Path.cwd()).resolve()
        found = scan(base, [f for f in repo_files(base) if matches(f, rc["files"])])
        files = {p: sorted(tokens[k]["alias"] for k in set(h) & set(tokens))
                 for p, h in found.items() if set(h) & set(tokens)}
        out["tests"] = {"repo": repo, "files": files}
        named = {c for h in found.values() for c in h.get(rec["alias"].upper(), [])}
        if len(criteria) == 1 and any(rec["alias"].upper() in h for h in found.values()):
            named.add(criteria[0])  # one criterion: the plain alias is enough
        out["criteria"] = {c: c in named for c in criteria}
        if not files:
            out["missing"].append("no test names this item or its children")
        owner = f" of {label(rec)}" if numbers(rec) else ""
        out["missing"] += [f"acceptance criterion {c}{owner} has no test naming {rec['alias']}.{c}"
                           for c, ok in out["criteria"].items() if not ok]
    else:
        out["missing"].append("tests not scanned: pass --repo to check the item's tests and criteria")
    # TD-6: the item's own tests (an item or full run), passing, on the commit being claimed.
    green = [r for r in runs if r["data"].get("expect") != "fail" and r["data"].get("mode") in ("item", "full")]
    if not green:
        out["missing"].append("no recorded run of this item's tests")
    else:
        last = green[-1]
        if not met(last["data"]):
            out["missing"].append(f"latest run {last['alias']} did not pass ({last['data'].get('outcome')})")
        if not last["data"].get("commit"):
            out["missing"].append(f"latest run {last['alias']} names no commit; record it with --commit")
        if last["data"].get("dirty"):
            out["missing"].append(f"latest run {last['alias']} was on uncommitted changes; rerun after committing")
        if repo and last["data"].get("repo") == repo and last["data"].get("commit"):
            head, _ = head_commit((root or Path.cwd()).resolve())
            if head and head != last["data"]["commit"]:
                out["missing"].append(f"latest run {last['alias']} is on {last['data']['commit'][:12]}, "
                                      f"not HEAD {head[:12]}; rerun")
    if (d.get("type") or d.get("work_type")) == "bug":
        reds = [i for i, r in enumerate(runs) if r["data"].get("expect") == "fail" and met(r["data"])]
        greens_after = [r for i, r in enumerate(runs)
                        if reds and i > reds[0] and r["data"].get("expect") != "fail" and met(r["data"])]
        out["red_then_green"] = bool(reds and greens_after)
        if not reds:
            out["missing"].append("bug: no recorded failing run of the reproduction test before the fix")
        elif not greens_after:
            out["missing"].append("bug: no passing run after the failing reproduction run")
    out["done"] = not out["missing"]
    return out


def summary(r: dict) -> dict:
    d = r["data"]
    return {"alias": r["alias"], "at": d.get("at"), "repo": d.get("repo"), "mode": d.get("mode"),
            "outcome": d.get("outcome"), "expect": d.get("expect"), "met": met(d),
            "total": d.get("counts", {}).get("total"), "commit": d.get("commit"), "dirty": d.get("dirty")}
